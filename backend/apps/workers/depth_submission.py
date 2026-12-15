"""Depth-map submission shared by the web endpoint and the MCP ``generate_depth`` tool.

A depth job is free (cost 0) and runs on the single external GPU worker, which claims queued rows FIFO. One user may
hold ``DEPTH_QUEUE_LIMIT`` queued or running jobs. Agent callers pass ``origin`` (the row's ``created_via`` and token
fields) and ``admit(values)``, which runs in the transaction that creates the row, so the agent's running-job cap and
rate limits count the job exactly as they count a paid one. The web passes neither.
"""
import uuid

from django.db import connection, transaction

from apps.common.leases import now_ms
from apps.common.responses import log_activity
from apps.generation.availability import available
from apps.generation.model_registry import model_definition
from apps.generation.models import Generation
from apps.generation.services import submission
from apps.generation.services.submission import Refused, refuse_hidden_project
from apps.library.services import idempotency
from apps.library.services.naming import assign_generation_naming
from apps.media.grants import authorize_upload_read
from apps.media.keys import InvalidMediaKey, validate_key

# Queued or running depth jobs one user may hold; the single external GPU worker claims FIFO.
DEPTH_QUEUE_LIMIT = 5
ENCODERS = ('vits', 'vitb', 'vitl')
MODEL = 'Depth Anything (Local)'


def finished_upload(user, key):
    """True for a ready upload key; any other namespace (generations, exports, depth output) is not a depth input."""
    try:
        validate_key(key)
        return key.startswith('uploads/') and authorize_upload_read(key, str(user.id)) is not None
    except (InvalidMediaKey, ValueError):
        return False


def queue_full(user_id):
    return Generation.objects.filter(kind='depth', status__in=('queued', 'running'), user_id=user_id).count() >= DEPTH_QUEUE_LIMIT


def submit_depth(actor, *, key, encoder=None, name='', track_characters=False, project_id=None, folder_id=None,
                 idempotency_key=None, origin=None, admit=None):
    """Queue a depth job on the uploaded video ``key`` and return the web's public item (camelCase, as before).

    Raises ``Refused`` (400 not a finished upload, 404 hidden project, 429 queue full) or, for an agent caller,
    ``AdmissionRefused``. A repeat with the same ``idempotency_key`` and values returns the first job.
    """
    values = {name: value for name, value in (('projectId', project_id), ('folderId', folder_id)) if value}
    refuse_hidden_project(actor, values)
    if not available(model_definition(MODEL)):
        raise Refused(400, {'error': 'Depth Anything is switched off.'}, code='MODEL_UNAVAILABLE')
    if not finished_upload(actor, key):
        raise Refused(400, {'error': 'The input video must be a finished upload.'})
    encoder = encoder if encoder in ENCODERS else 'vitb'
    prompt = f'Depth map: {name}' if name else 'Depth map'
    receipt = submission.receipt_key(idempotency_key, actor.id)
    identifier, now = uuid.uuid4(), now_ms()
    created = {}

    def create():
        # Checked in the row's transaction so a replay of an accepted job is never refused as "full".
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', [f'depth-queue:{actor.id}'])
        if queue_full(actor.id):
            raise Refused(429, {'error': 'Too many depth jobs are queued. Wait for one to finish.', 'code': 'DEPTH_QUEUE_FULL'})
        submission.admitted(admit, {'id': str(identifier), 'kind': 'depth', 'model': MODEL, 'costCents': 0})
        origin_fields = dict(origin or {})
        Generation.objects.create(id=identifier, kind='depth', status='queued', prompt=prompt, model=MODEL, aspect_ratio='16:9',
                                  resolution=encoder, track_characters=track_characters is True, reference_videos=[key],
                                  project_id=project_id or None, folder_id=folder_id or None, user_id=actor.id, cost_cents=0,
                                  created_at=now, updated_at=now, **origin_fields)
        assign_generation_naming(identifier, folder_id or None, project_id or None, now)
        item = dict(id=str(identifier), kind='depth', status='queued', prompt=prompt, model=MODEL, aspectRatio='16:9',
                    resolution=encoder, trackCharacters=track_characters is True, referenceVideos=[key], userId=str(actor.id),
                    costCents=0, createdAt=now, updatedAt=now, **submission.origin_values(origin))
        item.update(values)
        created['item'] = item
        return {'id': str(identifier)}

    try:
        if receipt is None:
            with transaction.atomic():
                create()
        else:
            result = idempotency.execute('GENERATION_ENQUEUE_DEPTH', {'key': key, 'encoder': encoder, 'name': name,
                                         'trackCharacters': track_characters is True, **values}, create,
                                         actor_id=actor.id, idempotency_key=receipt)
            if 'item' not in created:
                from apps.generation.serialization import generation_item
                return generation_item(Generation.objects.get(pk=result['id']))
    except idempotency.OrganizationError as error:
        raise submission.receipt_refused(error) from None
    except (Refused, submission.AdmissionRefused):
        raise
    except Exception:
        raise Refused(500, {'error': 'Failed to save the generation request.'}) from None
    log_activity(actor.id, 'generate', {'id': str(identifier), 'kind': 'depth', 'model': MODEL, 'costCents': 0})
    return created['item']
