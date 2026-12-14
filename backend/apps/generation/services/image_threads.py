"""Actor-scoped native NB3 follow-ups, admitted as ordinary paid image generations."""
import logging
import os
from uuid import UUID
from django.db import transaction, connection
from apps.common.leases import now_ms
from apps.integrations.errors import ProviderError
from apps.generation.models import Generation
from apps.generation.providers import nb3_interactions
from apps.generation.serialization import generation_item
from . import submission

logger = logging.getLogger('veevee.maintenance')


def get_turn(actor, identifier):
    try:
        identifier = UUID(str(identifier))
    except (ValueError, TypeError, AttributeError):
        raise submission.Refused(400, {'error': 'A generation id is required.'}) from None
    row = Generation.objects.filter(pk=identifier, image_thread_id__isnull=False).first()
    if row is None:
        raise submission.Refused(404, {'error': 'Image thread not found.'})
    submission.refuse_hidden_project(actor, source=row)
    if str(row.user_id) != str(actor.id) and actor.role != 'admin':
        raise submission.Refused(404, {'error': 'Image thread not found.'})
    return row


def eligible(parent, now=None):
    now = now_ms() if now is None else now
    return (parent.status == 'succeeded' and parent.task_id and parent.interaction_expires_at
            and parent.interaction_expires_at > now)


def parent_for_execution(item):
    # Recheck at execution: a job can wait in the queue past the parent's retention boundary.
    metadata = item.submission_input or {}
    if metadata.get('threadParentId') != str(item.image_parent_id) or metadata.get('threadId') != str(item.image_thread_id):
        raise ValueError('Image session metadata does not match its admitted request.')
    parent = Generation.objects.filter(pk=item.image_parent_id, image_thread_id=item.image_thread_id,
                                       user_id=item.user_id, project_id=item.project_id).first()
    if parent is None or not eligible(parent):
        raise ValueError('This image session has expired or was deleted. Generate a new image to continue.')
    return parent


def rows_for(turn):
    return Generation.objects.filter(image_thread_id=turn.image_thread_id, user_id=turn.user_id)


def read_thread(actor, identifier):
    turn = get_turn(actor, identifier)
    rows = list(rows_for(turn).order_by('created_at', 'id'))
    return {'items': [generation_item(row) for row in rows],
            'canContinue': bool(eligible(turn)), 'expiresAt': turn.interaction_expires_at}


def followup_body(parent, prompt):
    # Copy controls, never client-supplied provider ids, references or an ancestor's initial instruction.
    return {'imageParentId': str(parent.id), 'model': parent.model, 'prompt': prompt, 'aspectRatio': parent.aspect_ratio,
            'resolution': parent.resolution, 'projectId': str(parent.project_id) if parent.project_id else None,
            'folderId': str(parent.folder_id) if parent.folder_id else None,
            'imageGenerationOptions': (parent.submission_input or {}).get('generationOptions', {})}


def lock_thread(identifier):
    # Stable even after the first turn is deleted. A child stores independent provider history.
    number = UUID(str(identifier)).int & ((1 << 63) - 1)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [number])


def followup(actor, identifier, prompt, *, quote=False, idempotency_key=None):
    with transaction.atomic():
        parent = get_turn(actor, identifier)
        # Lock all submissions/deletions on a thread's root. One in-flight turn per thread avoids ambiguous context.
        lock_thread(parent.image_thread_id)
        parent = Generation.objects.select_for_update().get(pk=parent.id)
        if not eligible(parent):
            raise submission.Refused(409, {'error': 'This image session has expired or is not ready. Generate a new image to continue.'})
        if str(parent.user_id) != str(actor.id):
            raise submission.Refused(403, {'error': 'Only the image owner can continue its session.'})
        def admit(values):
            if rows_for(parent).filter(status__in=('queued', 'running')).exists():
                raise submission.Refused(409, {'error': 'Wait for the current turn to finish or cancel it.'})
        body = followup_body(parent, prompt)
        if quote:
            admit(None)
            return submission.quote_generation(actor, 'image', body)
        try:
            return submission.submit_generation(actor, 'image', body, idempotency_key=idempotency_key,
                                                thread_parent=parent, admit=admit)
        except submission.AdmissionRefused as error:
            raise error.error from None


def remove_provider_data(row, *, env=None):
    if row.task_id and nb3_interactions.uses_session(row):
        env = os.environ if env is None else env
        if env.get('MOCK_GENERATION') != '1':
            try:
                nb3_interactions.delete(row.task_id, env=env)
            except (ProviderError, OSError) as error:
                raise submission.Refused(502, {'error': 'The provider copy of this image session could not be deleted. Try again.'}) from error


def delete_thread(actor, identifier):
    from apps.generation.history_writes import keep_cost
    with transaction.atomic():
        turn = get_turn(actor, identifier)
        lock_thread(turn.image_thread_id)
        rows = list(rows_for(turn).select_for_update().order_by('created_at'))
        if any(row.status in ('queued', 'running', 'pending') or row.provider_status in
               ('SUBMISSION_PENDING', 'SUBMISSION_UNCERTAIN') for row in rows):
            raise submission.Refused(409, {'error': 'Finish or cancel every active turn before deleting the thread.'})
        # Each child stores its own copy of the full history. Partial failures keep all local rows for retry.
        for row in rows:
            remove_provider_data(row)
        for row in rows:
            keep_cost(row, actor.id)
        identifiers = [str(row.id) for row in rows]
        rows_for(turn).delete()
    return {'ok': True, 'deletedIds': identifiers}


def cleanup_expired(*, now=None, env=None, limit=100):
    now = now_ms() if now is None else now
    rows = Generation.objects.filter(interaction_expires_at__lte=now).exclude(status__in=('queued', 'running'))
    count = failed = 0
    for row in rows.order_by('interaction_expires_at')[:limit]:
        # Google also deletes at seven days. DELETE treats 404/410 as successful cleanup.
        try:
            remove_provider_data(row, env=env)
        except submission.Refused:
            logger.warning('Image session provider cleanup failed for generation %s', row.id, exc_info=True)
            failed += 1
            continue
        count += Generation.objects.filter(pk=row.id, interaction_expires_at=row.interaction_expires_at).update(
            interaction_expires_at=None, updated_at=now)
    return {'ok': not failed, 'expired': count, 'failed': failed}
