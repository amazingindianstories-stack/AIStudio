"""Actor-scoped native NB3 follow-ups, admitted as ordinary paid image generations."""
import os
from uuid import UUID
from django.db import transaction, connection
from apps.common.leases import now_ms
from apps.common.responses import log_activity
from apps.integrations.errors import ProviderError
from apps.generation import cost_basis
from apps.generation.models import Generation
from apps.generation.providers import nb3_interactions
from apps.generation.serialization import generation_item
from apps.projects import visibility
from . import mask_regions, submission

SESSION_EXPIRED = 'This image session has expired or was deleted. Generate a new image to continue.'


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
    if parent.status != 'succeeded':
        return False
    if not nb3_interactions.uses_session(parent):
        # A face-judged best-of root or an oversized follow-up has no provider session; its follow-up sends its image.
        return bool(parent.url)
    now = now_ms() if now is None else now
    return bool(parent.task_id and parent.interaction_expires_at and parent.interaction_expires_at > now)


def parent_for_execution(item):
    # Recheck at execution: a job can wait in the queue past the parent's retention boundary.
    metadata = item.submission_input or {}
    if metadata.get('threadParentId') != str(item.image_parent_id) or metadata.get('threadId') != str(item.image_thread_id):
        raise not_sent('Image session metadata does not match its admitted request.')
    parent = Generation.objects.filter(pk=item.image_parent_id, image_thread_id=item.image_thread_id,
                                       user_id=item.user_id, project_id=item.project_id).first()
    if parent is None or not eligible(parent):
        raise not_sent(SESSION_EXPIRED)
    return parent


def not_sent(message):
    # Refused before any provider request: the turn was certainly not billed.
    error = ValueError(message)
    error.billing = {'cost_cents': 0, 'cost_basis': cost_basis.NOT_BILLED}
    return error


def record_oversize(item):
    """After a follow-up's retrieval proved too large, keep its parent continuable, but never by the same route."""
    if not item.image_parent_id:
        return False
    with transaction.atomic():
        parent = Generation.objects.select_for_update().filter(pk=item.image_parent_id).first()
        if parent is None:
            return False
        usage = dict(parent.provider_usage or {})
        seeded = usage.get('interactionOversize') == 'seed' or (item.submission_input or {}).get('threadSeed')
        usage['interactionOversize'] = 'seed' if seeded else 'chain'
        Generation.objects.filter(pk=parent.pk).update(provider_usage=usage)
    return True


def rows_for(turn):
    return Generation.objects.filter(image_thread_id=turn.image_thread_id, user_id=turn.user_id)


def read_thread(actor, identifier):
    turn = get_turn(actor, identifier)
    rows = list(visibility.visible(actor, rows_for(turn)).order_by('created_at', 'id'))
    parent = next((row for row in reversed(rows) if row.status == 'succeeded'), None)
    chains = mask_regions.siblings(rows)
    return {'items': [generation_item(row, chains=chains) for row in rows], 'parentId': str(parent.id) if parent else None,
            'canContinue': bool(parent and eligible(parent)), 'expiresAt': parent.interaction_expires_at if parent else None}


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


def require_refinable(actor, parent):
    if not eligible(parent):
        raise submission.Refused(409, {'error': 'This image session has expired or is not ready. Generate a new image to continue.'})
    if str(parent.user_id) != str(actor.id):
        raise submission.Refused(403, {'error': 'Only the image owner can continue its session.'})


def price_followup(actor, parent, prompt):
    """Price an owned turn. Active-turn admission happens separately, so a retry can replay an existing job."""
    require_refinable(actor, parent)
    return submission.quote_generation(actor, 'image', followup_body(parent, prompt))


def followup(actor, identifier, prompt, *, quote=False, idempotency_key=None, origin=None, admit=None):
    with transaction.atomic():
        parent = get_turn(actor, identifier)
        # Lock all submissions/deletions on a thread's root. One in-flight turn per thread avoids ambiguous context.
        lock_thread(parent.image_thread_id)
        parent = Generation.objects.select_for_update().filter(pk=parent.id).first()
        if parent is None:
            raise submission.Refused(404, {'error': 'Image thread not found.'})
        def require_idle():
            if rows_for(parent).filter(status__in=('queued', 'running')).exists():
                raise submission.Refused(409, {'error': 'Wait for the current turn to finish or cancel it.'})
        if quote:
            require_idle()
            return price_followup(actor, parent, prompt)
        require_refinable(actor, parent)

        def admit_turn(values):
            if admit is not None:
                admit(values)
            require_idle()

        try:
            return submission.submit_generation(actor, 'image', followup_body(parent, prompt), idempotency_key=idempotency_key,
                                                origin=origin, thread_parent=parent, admit=admit_turn)
        except submission.AdmissionRefused as error:
            raise error.error from None


def remove_provider_data(row):
    if row.task_id and nb3_interactions.uses_session(row):
        if os.environ.get('MOCK_GENERATION') != '1':
            try:
                nb3_interactions.delete(row.task_id)
            except (ProviderError, OSError) as error:
                raise submission.Refused(502, {'error': 'The provider copy of this image session could not be deleted. Try again.'}) from error


def delete_thread(actor, identifier):
    from apps.generation.history_writes import keep_cost, deletion_detail
    if actor.role != 'admin':
        raise submission.Refused(403, {'error': 'Only admins can delete generations.'})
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
        details = [deletion_detail(row) for row in rows]
        for row in rows:
            keep_cost(row, actor.id)
        rows_for(turn).delete()
        for detail in details:
            log_activity(actor.id, 'delete', detail)
    return {'ok': True, 'deletedIds': [detail['id'] for detail in details]}


def cleanup_expired(*, now=None):
    # Local only: Google deletes each stored interaction at its own seven-day TTL.
    now = now_ms() if now is None else now
    expired = Generation.objects.filter(image_thread_id__isnull=False, interaction_expires_at__lte=now).exclude(status__in=('queued', 'running'))
    return {'ok': True, 'expired': expired.update(interaction_expires_at=None, updated_at=now)}
