"""Atomic global/per-user queue admission and the existing rolling spend gate."""
import math
import os

from django.db import connection, transaction
from django.db.models import Q

from apps.common.leases import now_ms
from apps.generation import cost_basis
from apps.generation.models import Generation
from apps.generation.serialization import generation_item
from .queue_snapshot import SQL as SNAPSHOT_SQL
from .deadline import QUEUE_EXECUTION_DEADLINE_MS

MAX_CONCURRENT = {'image': 10, 'video': 8, 'text': 4}    # running jobs across everyone
PER_USER_DEFAULT = PER_USER_MAX = 8                # maxConcurrentJobs: running image/video/text jobs per user
# BytePlus runs at most this many tasks per Seedance model per account (3 Individual, 10 Enterprise) and silently
# queues the rest on its side; keeping the excess in our queue keeps the order fair and visible.
LANE_SETTING, LANE_DEFAULT, LANE_MAX = 'seedanceConcurrency', 3, 50
SLOT_WAITING = 'SLOT_WAITING'
WORKER_SLOT_WAITING = 'WORKER_SLOT_WAITING'
SUBMISSION_PENDING = 'SUBMISSION_PENDING'
SUBMISSION_UNCERTAIN = 'SUBMISSION_UNCERTAIN'
WORKER_SLOT_MESSAGE = 'Waiting for a free worker slot'
SPEND_WINDOW_MS = 600000
HELD_MESSAGE = 'Waiting for the API rate-limit window to clear - this will start automatically.'


def numeric(raw, fallback):
    try:
        value = float(raw) if str(raw).strip() else 0.0
        return value if math.isfinite(value) else fallback
    except (ValueError, TypeError):
        return fallback


def spend_limit_cents():
    raw = os.environ.get('GEMINI_SPEND_LIMIT_CENTS')
    value = numeric(raw, 150)
    if raw is not None and value == 0:
        return 0
    return math.floor(value) if value > 0 else 150


def best_of_multiplier():
    return min(4, max(1, numeric(os.environ.get('FACE_BEST_OF'), 2) or 2))


def gemini_video_models():
    """Every Gemini Omni name and id, retired ones included: their spend stays in the window it was made in."""
    from apps.generation.model_registry import MODEL_REGISTRY
    return sorted(name for model in MODEL_REGISTRY if model.get('provider') == 'omni' for name in (model['id'], model['name']))


def non_gemini_image_models():
    """Image model names and ids billed by their own provider account (Seedream, Kling, OpenAI), never by the Gemini key:
    they neither spend nor wait on the Gemini window."""
    from apps.generation.model_registry import MODEL_REGISTRY
    return sorted(name for model in MODEL_REGISTRY if model['kind'] == 'image' and model.get('provider') in ('seedream', 'kling', 'openai')
                  for name in (model['id'], model['name']))


def bills_gemini(item):
    # Text jobs (board AI) call Gemini text models on the same key, so they share its spend window.
    return (item.kind == 'image' and item.model not in non_gemini_image_models()) or item.kind == 'text' or item.model in gemini_video_models()


def lane_models(item):
    """Model names sharing this video job's BytePlus model (versions of one model share its concurrency), else []."""
    from apps.generation.model_registry import MODEL_REGISTRY, is_provider_model, provider_model_id
    if item.kind == 'video' and is_provider_model(item.model, 'omnihuman'):
        return ['OmniHuman 2.0']
    if item.kind != 'video' or not is_provider_model(item.model, 'byteplus'):
        return []
    target = provider_model_id(item.model)
    names = set()
    for model in MODEL_REGISTRY:
        if model.get('provider') == 'byteplus' and provider_model_id(model['id']) == target:
            names.update((model['id'], model['name']))
    return sorted(names)


def lane_capacity():
    from apps.admin_dashboard.models import AppSetting
    from apps.admin_dashboard.views import LIMITS, parse
    return parse(AppSetting.objects.filter(key=LANE_SETTING).values_list('value', flat=True).first(), LIMITS[LANE_SETTING])


def lane_message(item):
    return f'Waiting for a free {item.model} slot - it starts automatically.'


def snapshot(item, *, now, best_of):
    with connection.cursor() as cursor:
        cursor.execute(SNAPSHOT_SQL, {'kind': item.kind, 'item_id': item.id, 'user_default': PER_USER_DEFAULT, 'user_max': PER_USER_MAX,
            'lane_models': lane_models(item), 'gemini_video_models': gemini_video_models(),
            'non_gemini_image_models': non_gemini_image_models(),
            'created_at': item.created_at, 'best_of': best_of,
            'window_start': now - SPEND_WINDOW_MS,
            'skirt_start': now - SPEND_WINDOW_MS - 6 * 60 * 60 * 1000})
        return dict(zip([column.name for column in cursor.description], cursor.fetchone()))


def affordable(item, current, best_of):
    limit = spend_limit_cents()
    return limit <= 0 or not current['window_rows'] or float(current['window_cents']) + (item.cost_cents or 0) * best_of <= limit


def reap_stale_running_images(*, now=None):
    now = now_ms() if now is None else now
    stale = Generation.objects.filter(status='running', updated_at__lt=now - QUEUE_EXECUTION_DEADLINE_MS - 60000, task_id__isnull=True).filter(
        Q(worker_lease_until__isnull=True) | Q(worker_lease_until__lte=now)).filter(
        Q(kind__in=('image', 'video', 'text')))
    # A row that died between the provider's acceptance and its receipt may be billed: keep the marker the delete and retry flows read.
    uncertain = stale.filter(provider_status__in=(SUBMISSION_PENDING, SUBMISSION_UNCERTAIN)).update(
        status='failed', provider_status=SUBMISSION_UNCERTAIN, completed_at=now, updated_at=now, cost_basis=cost_basis.BILLING_UNCONFIRMED,
        error='Generation timed out - the server process was interrupted. It may still have been accepted by the provider; check before retrying.')
    from .audio_submission import reap_stale_audio
    interrupted = {'status': 'failed', 'error': 'Generation timed out - the server process was interrupted.', 'completed_at': now, 'updated_at': now}
    # A video marks SUBMISSION_PENDING before its provider call, so one without the marker never reached the provider.
    # Image and text calls carry no marker and may have been answered (and billed) before the process died.
    unsent = stale.filter(kind='video').update(**interrupted, cost_cents=0, cost_basis=cost_basis.NOT_BILLED)
    return uncertain + unsent + stale.update(**interrupted, cost_basis=cost_basis.BILLING_UNCONFIRMED) + reap_stale_audio(now=now)


def queue_position(identifier, *, now=None):
    now = now_ms() if now is None else now
    item = Generation.objects.filter(pk=identifier).first()
    if item is None:
        return None
    if item.status != 'queued':
        return {'position': 0, 'status': item.status, 'item': generation_item(item)}
    if item.user_id is None:
        return {'position':1,'status':item.status,'heldForAuthentication':True,
            'heldReason':'An authenticated account is required. This legacy job needs reconciliation before submission.'}
    multiplier = best_of_multiplier()
    current = snapshot(item, now=now, best_of=multiplier)
    if not current['user_eligible']:
        return {'position': 1, 'status': item.status, 'heldForConcurrency': True}
    position = max(0, current['running'] + current['older'] - (MAX_CONCURRENT.get(item.kind, 2) - 1))
    if lane_models(item):
        lane = max(0, current['lane_running'] + current['lane_older'] - (lane_capacity() - 1))
        if lane > position:
            return {'position': lane, 'status': item.status, 'heldForProvider': True, 'heldReason': lane_message(item)}
    if position > 0 or not bills_gemini(item) or affordable(item, current, multiplier):
        return {'position': position, 'status': item.status}
    oldest = current['oldest_updated_at']
    return {'position': 1, 'status': item.status, 'heldForBudget': True,
            'heldReason': HELD_MESSAGE,
            'retryAfterMs': 5000 if oldest is None else min(max(oldest + SPEND_WINDOW_MS - now, 5000), SPEND_WINDOW_MS)}


def admit_job(identifier, *, now=None, owner=None, held=None):
    """Move a queued job to running when every limit allows it. `held` (a list) receives 'lane' when only the
    provider's per-model limit kept it queued."""
    now = now_ms() if now is None else now
    with transaction.atomic():
        row = Generation.objects.filter(pk=identifier).first()
        if row is None or row.status != 'queued' or row.kind not in MAX_CONCURRENT or row.user_id is None:
            return None
        with connection.cursor() as cursor:
            # Fixed order: spend, kind, user. Gemini kinds share one budget, so they also serialize on it.
            keys = ('generation-kind:' + row.kind, 'generation-user:' + str(row.user_id or row.id))
            if bills_gemini(row):
                keys = ('generation-spend:gemini',) + keys
            for key in keys:
                cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', [key])
        fresh = Generation.objects.filter(pk=identifier, status='queued').first()
        if fresh is None or (owner is not None and fresh.worker_lease_id != owner):
            return None
        from .mask_regions import ready
        if not ready(fresh):
            return None
        multiplier = best_of_multiplier()
        current = snapshot(fresh, now=now, best_of=multiplier)
        if not current['user_eligible'] or current['running'] + current['older'] >= MAX_CONCURRENT[fresh.kind]:
            return None
        if lane_models(fresh) and current['lane_running'] + current['lane_older'] >= lane_capacity():
            if held is not None:
                held.append('lane')
            return None
        if bills_gemini(fresh) and not affordable(fresh, current, multiplier):
            return None
        cleared = {'provider_status': None, 'progress_message': None} if fresh.provider_status in (SLOT_WAITING, WORKER_SLOT_WAITING) else {}
        if not Generation.objects.filter(pk=identifier, status='queued').update(status='running', updated_at=now, **cleared):
            return None
        return Generation.objects.get(pk=identifier)


def show_worker_slot_wait(item):
    """Label admissible, unclaimed queued rows and unlabel held ones; replace a stale provider-slot wait but no other wait."""
    if item.status != 'queued' or item.provider_status not in (None, '', SLOT_WAITING, WORKER_SLOT_WAITING):
        return
    position = queue_position(item.id)
    if not position or position['status'] != 'queued':
        return
    now = now_ms()
    unclaimed = Generation.objects.filter(pk=item.id, status='queued').filter(
        Q(worker_lease_until__isnull=True) | Q(worker_lease_until__lte=now))
    if position['position'] != 0:
        changed = unclaimed.filter(provider_status=WORKER_SLOT_WAITING).update(
            provider_status=None, progress_message=None, updated_at=now)
    else:
        changed = unclaimed.filter(Q(provider_status__isnull=True) | Q(provider_status='') | Q(provider_status=SLOT_WAITING)).update(
            provider_status=WORKER_SLOT_WAITING, progress_message=WORKER_SLOT_MESSAGE, updated_at=now)
    if changed:
        from apps.generation.realtime import publish_best_effort
        publish_best_effort(Generation.objects.get(pk=item.id))


WORKER_ERROR = 'WORKER_ERROR'
WORKER_ERROR_LIMIT = 20
WORKER_ERROR_MAX_DELAY_MS = 600000


def record_worker_error(identifier, *, now=None, limit=WORKER_ERROR_LIMIT):
    """Back a row off after an exception outside the executor, and fail it after `limit` attempts.

    Only a row nobody holds is touched. The accepted task id stays on the row, so a failed row is
    never resubmitted. Returns 'backoff', 'failed' or None (row held, settled or gone)."""
    now = now_ms() if now is None else now
    free = Q(worker_lease_until__isnull=True) | Q(worker_lease_until__lte=now)
    row = Generation.objects.filter(free, pk=identifier, status__in=('queued', 'running')).first()
    if row is None:
        return None
    attempts = (row.poll_error_count or 0) + 1
    fenced = Generation.objects.filter(free, pk=identifier, status=row.status, poll_error_count=row.poll_error_count)
    if attempts >= limit:
        changed = fenced.update(status='failed', provider_status=WORKER_ERROR, poll_error_count=attempts,
            error='Generation could not be processed. Please try again.', completed_at=now, updated_at=now,
            worker_lease_id=None, worker_lease_until=None)
        return 'failed' if changed else None
    delay = min(2 ** attempts, WORKER_ERROR_MAX_DELAY_MS // 1000) * 1000
    changed = fenced.update(poll_error_count=attempts, next_poll_at=now + delay)
    return 'backoff' if changed else None
