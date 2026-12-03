"""One durable provider status state machine shared by workers and reconciliation.

Provider/transport errors stay retryable. Every terminal mutation compares the
observed task/status/version and, when supplied, worker ownership.
"""
import os
from urllib.parse import urlsplit
from uuid import uuid4

from django.db import transaction
from django.db.models import F

from apps.common.leases import now_ms
from apps.generation.model_registry import is_provider_model, model_definition
from apps.generation import cost_basis, provider_cost, provider_errors
from apps.generation.models import Generation
from apps.generation.providers import magnific, omni, omnihuman
from apps.generation.realtime import publish_best_effort
from apps.media import persistence
from apps.media.errors import MediaTooLargeError
from apps.integrations.remote import get_media_fetcher
from apps.media.storage import get_storage
from . import coordinator, video_posters
from .deadline import Cancellation
from .pricing import seedance_token_cost


OMNIHUMAN_VIDEO_MAX_BYTES = 4 * 1024 * 1024 * 1024
OMNIHUMAN_DOWNLOAD_SECONDS = 600
OMNIHUMAN_DOWNLOAD_WINDOW_MS = 45 * 60 * 1000
OMNIHUMAN_TASK_LIFETIME_MS = 12 * 60 * 60 * 1000
OMNIHUMAN_DOWNLOAD_FAILED = 'OmniHuman finished, but its original video could not be saved before the output link expired. Nothing was resubmitted.'
OMNIHUMAN_TOO_LARGE = "The OmniHuman original exceeds Veevee's 4 GB storage limit. Contact the team to recover this provider task."

MAGNIFIC_VIDEO_MAX_BYTES = 4 * 1024 * 1024 * 1024
# A 3.5 GB ProRes master needs ~6 MB/s to land in this budget; three attempts
# still start inside the 30-minute link lifetime. The lease heartbeat keeps the
# job claimed meanwhile, and the second worker slot keeps serving other jobs.
MAGNIFIC_VIDEO_DOWNLOAD_SECONDS = 600
# Output links expire 30 minutes after generation (docs.magnific.com/quickstart); six attempts with the
# download backoff below span about 12 minutes of retries, inside that window.
MAGNIFIC_SAVE_ATTEMPTS = 6
MAGNIFIC_TOO_LARGE = 'The upscaled master is larger than 4 GB and could not be stored. Use H.264, a lower resolution or a shorter clip.'
MAGNIFIC_SAVE_FAILED = 'The upscaled master could not be downloaded and stored.'
# Image results are held in memory (2 GB worker, two jobs at a time): bound the
# download, then decode in streaming mode. Creative output is at most 25.3 MP
# (docs.magnific.com, Upscaler Creative API reference); Precision publishes none.
MAGNIFIC_IMAGE_MAX_BYTES = 80 * 1024 * 1024
MAGNIFIC_IMAGE_MAX_PIXELS = 160000000
MAGNIFIC_IMAGE_TOO_LARGE = 'The upscaled image is larger than Veevee can store (80 MB or 160 megapixels). Choose a smaller scale or source image.'


# Marks a job whose provider task is finished and only our download is left (the Seedance lane no longer counts it).
DOWNLOAD_PENDING = 'DOWNLOAD_PENDING'
# Continuous provider/download errors are retried this long (summed backoff), then the job ends instead of
# occupying a worker and a lane slot forever. The task is never resubmitted.
GIVE_UP_MS = 6 * 60 * 60 * 1000
POLL_ABANDONED = ('We could not confirm this job with the provider for over 6 hours, so it was stopped. '
                  'It may have finished there; nothing was resubmitted.')
DOWNLOAD_ABANDONED = ('The provider finished this job, but its output could not be downloaded and saved for over '
                      '6 hours, so it was stopped. Nothing was resubmitted.')


def retry_after_ms(count):
    return min(60000, 30000 * 2 ** max(0, min(10, (count or 1) - 1)))


def download_retry_ms(count):
    return min(300000, 30000 * 2 ** max(0, min(10, (count or 1) - 1)))


def waited_ms(delay, count):
    """Backoff already slept before the count-th consecutive failure."""
    return sum(delay(index) for index in range(1, count))


def video_extension(result):
    if result.get('outputFormat') in ('mov', 'mp4'):
        return result['outputFormat']
    path = urlsplit(result.get('url') or result.get('videoUrl') or '').path.lower()
    return 'mov' if path.endswith('.mov') else 'webm' if path.endswith('.webm') else 'mp4'


class Dependencies:
    def __init__(self, signal=None, **overrides):
        self.signal = signal
        self.__dict__.update(overrides)

    now = staticmethod(now_ms)
    def save_url(self, url, ext, identifier, metadata):
        return persistence.save_from_url_with_metadata(url, ext, identifier, metadata,
            fetcher=get_media_fetcher(signal=self.signal))
    save_base64 = staticmethod(persistence.save_base64_with_metadata)
    save_buffer = staticmethod(persistence.save_buffer_with_metadata)
    extract_frame = staticmethod(persistence.extract_last_frame_server)
    publish = staticmethod(publish_best_effort)
    mock = staticmethod(lambda: os.environ.get('MOCK_GENERATION') == '1')
    make_poster = staticmethod(video_posters.poster_ref)

    def read_reference(self, ref):
        return get_storage().read_as_base64(ref)

    def get_video(self, task_id, *, signal):
        from apps.generation.providers.seedance import get_video_task
        return get_video_task(task_id, signal=signal)

    def get_higgsfield(self, task_id, *, signal):
        from apps.generation.providers.higgsfield import job_status
        return job_status(task_id, signal=signal)

    get_omnihuman = staticmethod(omnihuman.get_video_task)
    get_omni = staticmethod(omni.get_video_status)
    get_magnific = staticmethod(magnific.get_upscale_status)
    get_magnific_video = staticmethod(magnific.get_video_upscale_status)

    def save_magnific_video(self, url, ext, identifier, metadata):
        # Same allowlisted fetcher, streamed to a spool file; ProRes masters
        # get a larger cap within the worker's per-job budget.
        import copy
        from apps.integrations.remote import SafeMediaFetcher
        fetcher = get_media_fetcher(signal=self.signal)
        if isinstance(fetcher, SafeMediaFetcher):
            # Same hosts, resolver and pinning; only the size cap and time budget differ.
            fetcher = copy.copy(fetcher)
            fetcher.max_bytes, fetcher.total_timeout = MAGNIFIC_VIDEO_MAX_BYTES, MAGNIFIC_VIDEO_DOWNLOAD_SECONDS
        return persistence.save_from_url_with_metadata(url, ext, identifier, metadata, fetcher=fetcher)

    def save_omnihuman_video(self, url, ext, identifier, metadata):
        import copy
        from apps.integrations.remote import SafeMediaFetcher
        fetcher = get_media_fetcher(signal=self.signal)
        if isinstance(fetcher, SafeMediaFetcher):
            fetcher = copy.copy(fetcher)
            fetcher.max_bytes, fetcher.total_timeout = OMNIHUMAN_VIDEO_MAX_BYTES, OMNIHUMAN_DOWNLOAD_SECONDS
            with fetcher.open_file(url) as (stream, _):
                from apps.generation.providers.omnihuman import video_container
                return persistence.save_video_stream_with_metadata(stream, video_container(stream), identifier, metadata)
        data, _ = fetcher(url)
        import io
        from apps.generation.providers.omnihuman import video_container
        return persistence.save_buffer_with_metadata(data, video_container(io.BytesIO(data)), identifier, metadata)

    def fetch(self, url):
        return get_media_fetcher(signal=self.signal)(url)

    def fetch_magnific_image(self, url):
        # Stop at the cap while streaming instead of reading the fetcher's
        # general 512 MB allowance into memory first.
        from apps.integrations.remote import SafeMediaFetcher
        fetcher = get_media_fetcher(signal=self.signal)
        if isinstance(fetcher, SafeMediaFetcher):
            with fetcher.open_file(url, max_bytes=MAGNIFIC_IMAGE_MAX_BYTES) as (stream, mime):
                return stream.read(), mime
        return fetcher(url)

    def judge_identity(self, reference, frame, signal):
        from apps.generation.prompting.face_judge import judge_identity
        return judge_identity(reference, frame, signal=signal)

    def judge_candidate(self, reference, frame, signal):
        from apps.generation.prompting.face_judge import judge_candidate
        return judge_candidate(reference, frame, signal=signal)


def _moderation(message):
    from apps.generation.providers.seedance import is_moderation_message, MODERATION_MESSAGE
    blocked = is_moderation_message(message or '')
    return blocked, MODERATION_MESSAGE if blocked else message or 'Generation failed.'


def _learned_message(item, failures):
    """Managed portraits: a privacy rejection of an inline image marks it as a face (so Retry registers it) and
    returns the copy that says so; None when nothing was learned."""
    from . import portrait_prepare
    if any(portrait_prepare.privacy_rejection(result.get('error'), result.get('raw')) for result in failures) and portrait_prepare.learn_from_rejection(item):
        return portrait_prepare.REJECTED_MESSAGE
    return None


def _with_records(item, *records):
    """The row's provider_responses with these failure records appended (model stamped), for a terminal update."""
    added = [{**record, 'model': record.get('model') or item.model} for record in records if provider_errors.is_record(record)]
    if not added:
        return {}
    existing = item.provider_responses if isinstance(item.provider_responses, list) else []
    return {'provider_responses': [*existing, *added]}


def _local_record(item, code, error=None, *, phase):
    """Our side gave up on this task (status checks or the output download): its task id and what failed."""
    provider = provider_errors.provider_for_model(item.model) or 'unknown'
    message = (str(error) or type(error).__name__) if error is not None else code
    return provider_errors.local(provider, code, message, phase=phase, task_id=item.task_id)


def _metadata(item):
    return {'kind': item.kind, 'model': item.model, 'requestedAspectRatio': item.aspect_ratio}


def _billed_failed(cost=None):
    """Updates for a job the provider completed and billed but that failed on Veevee's side."""
    return {**(cost or {}), 'cost_basis': cost_basis.BILLED_FAILED}


def _token_cost(item, results, *, share=None):
    """Cost and usage of these rendered Seedance tasks from the tokens each reported; {} (the estimate stays) when
    the first reported none. A later task without a count keeps ``share`` cents of the estimate. A job with no rate
    for its resolution keeps its estimate and the token counts, so a finished render is never failed over pricing."""
    if not provider_cost.reconciles_from_tokens(item.model):
        return {}
    tokens = [provider_cost.billed_tokens(result) for result in results]
    if tokens[0] is None or (share is None and None in tokens):
        return {}
    try:
        cost = seedance_token_cost(item, [value for value in tokens if value is not None])
    except ValueError:
        return {'provider_usage': {'tokens': tokens}}
    if cost is None:
        return {}
    cost += sum(provider_cost.half_up(share) for value in tokens if value is None)
    return {'cost_cents': cost, 'cost_basis': cost_basis.RECONCILED, 'provider_usage': {'tokens': tokens}}


def _magnific_cost(outcome):
    return {'cost_cents': outcome['costCents']} if type(outcome.get('costCents')) is int else {}


def _failed_cost(item, results):
    """Cost of a job whose provider tasks all ended failed. ModelArk bills no failed or moderated task (its docs: "No
    fee is charged if generation fails"), so a Seedance job is free when every task reports `failed`; one that
    expired, or another provider's failure, keeps its estimate as billing_unconfirmed. Others are unchanged."""
    if provider_cost.reconciles_from_tokens(item.model):
        if all(str(result.get('providerStatus') or '').lower() == 'failed' for result in results):
            return {'cost_cents': 0, 'cost_basis': cost_basis.NOT_BILLED}
        return {'cost_basis': cost_basis.BILLING_UNCONFIRMED}
    if provider_cost.priced(item.model):
        return {'cost_basis': cost_basis.BILLING_UNCONFIRMED}
    return {}


def _terminal(item, updates, deps, signal, owner, provider):
    signal.check()
    timestamp = deps.now()
    if updates.get('status') == 'cancelled':
        from .cancellation import COST_UNCONFIRMED
        updates = {**updates, 'cost_basis': COST_UNCONFIRMED, 'cancellation_state': 'confirmed', 'next_poll_at': None}
    elif updates.get('status') in ('succeeded', 'failed'):
        updates = {'cancellation_state': None, **updates}
    if (updates.get('status') in ('failed', 'cancelled') and item.task_id and 'provider_usage' not in updates
            and provider_cost.reconciles_from_tokens(item.model)):
        # Every task the job ran, for the billing resolver (cost_resolution) to ask ModelArk about.
        updates = {**updates, 'provider_usage': {'taskIds': [item.task_id, *(item.candidate_task_ids or [])]}}
    if updates.get('status') == 'succeeded' and item.kind == 'video' and updates.get('url') and not (item.poster or updates.get('poster')):
        # The master is stored; a missing poster is only retried by the backfill, never a reason to hold the result.
        poster = deps.make_poster(updates['url'])
        if poster:
            updates = {**updates, 'poster': poster}
    defaults = {'url': None, 'error': None, 'moderation_blocked': None,
                'completed_at': item.completed_at or timestamp, 'updated_at': max(timestamp, item.updated_at + 1)}
    persisted = coordinator.compare_and_set_outcome(item, {**defaults, **provider, **updates}, owner=owner)
    if persisted is None:
        return {'kind': 'raced'}
    deps.publish(persisted)
    return {'kind': persisted.status, 'item': persisted}


def _pending(item, deps, signal, owner, provider, delay=5000):
    signal.check()
    with transaction.atomic():
        query = coordinator.expected_version(item, owner=owner).filter(task_id=item.task_id)
        if not query.update(poll_error_count=0, last_poll_error_at=None):
            return {'kind': 'raced'}
        persisted = coordinator.schedule_generation(item, now=deps.now(), delay_ms=delay, provider=provider, owner=owner)
    return {'kind': 'pending', 'item': persisted} if persisted else {'kind': 'raced'}


def _poll_error(item, deps, owner, error=None):
    with transaction.atomic():
        query = coordinator.expected_version(item, owner=owner).filter(task_id=item.task_id)
        if not query.update(poll_error_count=F('poll_error_count') + 1, last_poll_error_at=deps.now()):
            return {'kind': 'raced'}
        current = Generation.objects.get(pk=item.id)
        abandoned = waited_ms(retry_after_ms, current.poll_error_count) >= GIVE_UP_MS
        delay = retry_after_ms(current.poll_error_count)
        if not abandoned:
            coordinator.schedule_generation(current, now=deps.now(), delay_ms=delay, owner=owner)
    if abandoned:
        record = getattr(error, 'provider_response', None)
        record = record if provider_errors.is_record(record) else _local_record(current, 'poll_abandoned', error, phase='status')
        # Veevee stopped watching a task the provider may still finish (and bill).
        return _terminal(current, {'status': 'failed', 'error': POLL_ABANDONED, 'cancellation_state': current.cancellation_state,
                                   'cost_basis': cost_basis.BILLING_UNCONFIRMED, **_with_records(current, record)}, deps,
                         Cancellation(30000), owner, {})
    return {'kind': 'poll_error', 'pollErrorCount': current.poll_error_count, 'retryAfterMs': delay}


def _download_error(item, deps, owner, message, *, max_attempts=None, window_ms=None, error=None, cost=None):
    """The provider reported completion but fetching the output failed. Download attempts count from the first
    failure, not from earlier status-check errors; the job ends at the attempt cap or when the window is spent.
    The provider finished (and billed) the work, so the job ends billed_failed, at ``cost`` (the provider's own
    amount for it) when known."""
    count = (item.poll_error_count or 0) if item.provider_status == DOWNLOAD_PENDING else 0
    count += 1
    if (max_attempts and count >= max_attempts) or (window_ms and waited_ms(download_retry_ms, count) >= window_ms):
        record = _local_record(item, 'output_download_failed', error, phase='download')
        return _terminal(item, {'status': 'failed', 'error': message, **_billed_failed(cost), **_with_records(item, record)},
                         deps, Cancellation(30000), owner, {'provider_status': 'COMPLETED'})
    with transaction.atomic():
        query = coordinator.expected_version(item, owner=owner).filter(task_id=item.task_id)
        if not query.update(poll_error_count=count, last_poll_error_at=deps.now(), provider_status=DOWNLOAD_PENDING):
            return {'kind': 'raced'}
        delay = download_retry_ms(count)
        coordinator.schedule_generation(Generation.objects.get(pk=item.id), now=deps.now(), delay_ms=delay, owner=owner)
    return {'kind': 'poll_error', 'pollErrorCount': count, 'retryAfterMs': delay}


def _omnihuman_output(item, deps, owner):
    """Remember completion observation without storing the bearer URL. Survives worker restarts."""
    records = item.provider_responses if isinstance(item.provider_responses, list) else []
    first = next((entry.get('omnihumanOutputFirstSeenAt') for entry in records
                  if isinstance(entry, dict) and type(entry.get('omnihumanOutputFirstSeenAt')) is int), None)
    if first is not None:
        return item, deps.now() - first >= OMNIHUMAN_DOWNLOAD_WINDOW_MS
    timestamp = max(deps.now(), item.updated_at + 1)
    with transaction.atomic():
        if not coordinator.expected_version(item, owner=owner).filter(task_id=item.task_id).update(
                provider_responses=[*records, {'omnihumanOutputFirstSeenAt': deps.now()}],
                provider_status=DOWNLOAD_PENDING, poll_error_count=0, last_poll_error_at=None, updated_at=timestamp):
            return None, False
        return Generation.objects.get(pk=item.id), False


def _best_of(item, deps, signal, owner, provider):
    results = []
    for task_id in [item.task_id, *(item.candidate_task_ids or [])]:
        signal.check()
        results.append({'taskId': task_id, **deps.get_video(task_id, signal=signal)})
    if any(result['status'] not in ('succeeded', 'failed', 'cancelled') for result in results):
        return _pending(item, deps, signal, owner, provider)
    succeeded = [result for result in results if result['status'] == 'succeeded' and result.get('videoUrl')]
    if not succeeded:
        # The candidate ids are cleared below; the billing resolver (cost_resolution) still needs every task.
        tasks = {'provider_usage': {'taskIds': [result['taskId'] for result in results]}}
        if all(result['status'] == 'cancelled' for result in results):
            return _terminal(item, {'status': 'cancelled', 'candidate_task_ids': None, **tasks}, deps, signal, owner, provider)
        blocked = any(_moderation(result.get('error'))[0] for result in results)
        reason = next((result['error'] for result in results if result.get('error')), 'All candidates failed to generate.')
        if blocked:
            reason = _learned_message(item, results) or _moderation('safety blocked')[1]
        records = [result.get('providerError') for result in results]
        # A cancelled candidate may have been billed before it stopped; only all-failed is certainly free.
        cost = _failed_cost(item, results) if all(result['status'] == 'failed' for result in results) else {'cost_basis': cost_basis.BILLING_UNCONFIRMED}
        return _terminal(item, {'status': 'failed', 'error': reason, 'moderation_blocked': blocked, 'candidate_task_ids': None,
                                **tasks, **cost, **_with_records(item, *records)}, deps, signal, owner, provider)
    winner, judge_score = succeeded[0], None
    reference = deps.read_reference(item.reference_images[0]) if item.reference_images else None
    if reference:
        judged = []
        for result in succeeded:
            signal.check()
            try:
                frame = deps.extract_frame(result['videoUrl'])
                judged.append((result, frame))
            except Exception:
                signal.check()
        if len(judged) > 1:
            if os.environ.get('JUDGE_COMPOSITE') == '1':
                from apps.generation.prompting.face_judge import select_best_candidate
                scores = [deps.judge_candidate(reference, frame, signal) for _, frame in judged]
                best = select_best_candidate(scores, 8)
                judge_score = scores[best]
            else:
                scores = [deps.judge_identity(reference, frame, signal) for _, frame in judged]
                best = max(range(len(scores)), key=lambda index: scores[index] if scores[index] is not None else -1)
                judge_score = {'identity': scores[best]} if scores[best] is not None else None
            winner = judged[best][0]
    signal.check()
    try:
        saved = deps.save_url(winner['videoUrl'], video_extension(winner), f'{item.id}/{uuid4().hex}', _metadata(item))
    except Exception as error:
        return _download_error(item, deps, owner, DOWNLOAD_ABANDONED, window_ms=GIVE_UP_MS, error=error,
                               cost=_best_of_cost(item, winner, succeeded, results))
    updates = {'status': 'succeeded', 'url': saved['url'], 'aspect_ratio': saved.get('aspectRatio') or item.aspect_ratio,
        'candidate_task_ids': None, 'judge_score': judge_score}
    if winner['taskId'] != item.task_id:
        updates['task_id'] = winner['taskId']       # Finalize and callbacks must name the clip the artist is looking at
    updates.update(_best_of_cost(item, winner, succeeded, results))
    return _terminal(item, updates, deps, signal, owner, provider)


def _best_of_cost(item, winner, succeeded, results):
    """Token cost of every candidate that rendered, once the winner reports its tokens; else the estimate stays.

    Each rendered candidate is billed, so the row's cost is their sum (a candidate without tokens keeps its share of
    the estimate); candidates that failed or were cancelled add nothing.
    """
    return _token_cost(item, [winner, *(result for result in succeeded if result is not winner)],
                       share=(item.cost_cents or 0) / len(results))


def advance_magnific(item, *, signal=None, owner=None, dependencies=None):
    if item.model not in magnific.MODELS or item.kind != 'image' or not item.task_id:
        raise ValueError('Generation is not a Magnific job.')
    if item.status in ('succeeded', 'failed', 'cancelled'):
        return {'kind': item.status, 'item': item}
    deps, signal = dependencies or Dependencies(), signal or Cancellation(60000)
    if deps.mock() and item.task_id == 'mock-magnific-'+str(item.id):
        source=(item.submission_input or {}).get('source')
        if not source:
            raise ValueError('Mock upscale requires its persisted reference.')
        return _terminal(item,{'status':'succeeded','url':source},deps,signal,owner,{'provider_status':'MOCK_COMPLETED'})
    outcome = deps.get_magnific(item.task_id, model=item.model, signal=signal)
    if outcome['status'] == 'running':
        return _pending(item, deps, signal, owner, {'provider_status': 'IN_PROGRESS'})
    if outcome['status'] == 'failed':
        return _terminal(item, {'status': 'failed', 'error': outcome.get('error') or 'Magnific upscale task failed.',
                                **_with_records(item, outcome.get('providerError'))}, deps, signal, owner, {'provider_status': 'FAILED'})
    signal.check()
    try:
        data, _ = deps.fetch_magnific_image(outcome['generatedUrl'])
        extension = magnific_image_extension(data)
        saved = deps.save_buffer(data, extension, f'{item.id}/{uuid4().hex}', _metadata(item))
    except MediaTooLargeError:
        return _terminal(item, {'status': 'failed', 'error': MAGNIFIC_IMAGE_TOO_LARGE, **_billed_failed(_magnific_cost(outcome))},
                         deps, Cancellation(30000), owner, {'provider_status': 'COMPLETED'})
    except Exception as error:
        # Links expire 30 minutes after completion; retrying past a few spaced
        # attempts only leaves the job running forever.
        return _download_error(item, deps, owner, MAGNIFIC_SAVE_FAILED, max_attempts=MAGNIFIC_SAVE_ATTEMPTS, error=error,
                               cost=_magnific_cost(outcome))
    updates = {'status': 'succeeded', 'url': saved['url'], 'aspect_ratio': saved.get('aspectRatio') or item.aspect_ratio}
    if type(outcome.get('costCents')) is int:
        updates.update(cost_cents=outcome['costCents'], cost_basis=cost_basis.RECONCILED)
    # The master is stored: record it even if the job's own budget ran out meanwhile.
    return _terminal(item, updates, deps, Cancellation(30000), owner, {'provider_status': 'COMPLETED'})


def magnific_image_extension(data):
    """Format and size from the header, then a full streaming decode in bounded memory."""
    from apps.generation.services.seedream_references import require_native_image_runtime
    if not data or len(data) > MAGNIFIC_IMAGE_MAX_BYTES:
        raise MediaTooLargeError('Magnific output is empty or too large.') if data else ValueError('Magnific output is empty.')
    pyvips = require_native_image_runtime()
    image = pyvips.Image.new_from_buffer(data, '', access='sequential', fail_on='error')
    loader = image.get('vips-loader')
    extension = next((ext for kind, ext in (('jpeg', 'jpg'), ('png', 'png'), ('webp', 'webp')) if kind in loader), None)
    if not extension or (image.get('n-pages') if image.get_typeof('n-pages') else 1) > 1:
        raise ValueError('Magnific output is not a supported image.')
    if image.width * image.height > MAGNIFIC_IMAGE_MAX_PIXELS:
        raise MediaTooLargeError('Magnific output exceeds the pixel limit.')
    image.avg()  # Complete decode, including truncated-tail failures.
    return extension


def advance_magnific_video(item, *, signal=None, owner=None, dependencies=None):
    if item.model not in magnific.VIDEO_MODELS or item.kind != 'video' or not item.task_id:
        raise ValueError('Generation is not a Magnific video job.')
    if item.status in ('succeeded', 'failed', 'cancelled'):
        return {'kind': item.status, 'item': item}
    deps, signal = dependencies or Dependencies(), signal or Cancellation(60000)
    source = (item.submission_input or {}).get('source')
    if deps.mock() and item.task_id == 'mock-magnific-'+str(item.id):
        if not source:
            raise ValueError('Mock upscale requires its persisted reference.')
        return _terminal(item, {'status': 'succeeded', 'url': source}, deps, signal, owner, {'provider_status': 'MOCK_COMPLETED'})
    output_format = ((item.submission_input or {}).get('params') or {}).get('outputFormat') or 'h264'
    outcome = deps.get_magnific_video(item.task_id, model=item.model, output_format=output_format, signal=signal)
    if outcome['status'] == 'running':
        return _pending(item, deps, signal, owner, {'provider_status': 'IN_PROGRESS'}, 10000)
    if outcome['status'] == 'failed':
        return _terminal(item, {'status': 'failed', 'error': outcome.get('error') or 'Magnific upscale task failed.',
                                **_with_records(item, outcome.get('providerError'))}, deps, signal, owner, {'provider_status': 'FAILED'})
    url = outcome['generatedUrl']
    signal.check()
    try:
        # Native container and bytes are kept: MP4 for H.264, the .mov master for ProRes.
        saved = deps.save_magnific_video(url, video_extension({'url': url}), f'{item.id}/{uuid4().hex}', _metadata(item))
    except MediaTooLargeError:
        return _terminal(item, {'status': 'failed', 'error': MAGNIFIC_TOO_LARGE, **_billed_failed(_magnific_cost(outcome))},
                         deps, Cancellation(30000), owner, {'provider_status': 'COMPLETED'})
    except Exception as error:
        return _download_error(item, deps, owner, MAGNIFIC_SAVE_FAILED, max_attempts=MAGNIFIC_SAVE_ATTEMPTS, error=error,
                               cost=_magnific_cost(outcome))
    # The master is stored: record it even if the job's own budget ran out meanwhile.
    return _terminal(item, {'status': 'succeeded', 'url': saved['url'], 'aspect_ratio': saved.get('aspectRatio') or item.aspect_ratio},
                     deps, Cancellation(30000), owner, {'provider_status': 'COMPLETED'})


def advance(item, *, source='cron', signal=None, owner=None, provider=None, callback_received_at=None, dependencies=None):
    if item.status in ('succeeded', 'failed', 'cancelled'):
        return {'kind': item.status, 'item': item}
    if not item.task_id:
        return {'kind': 'pending', 'item': item}
    deps = dependencies or Dependencies(signal=signal if source == 'worker' else None)
    signal = signal or Cancellation(900000 if is_provider_model(item.model, 'omnihuman') else 60000)
    provider = dict(provider or {})
    if callback_received_at:
        provider['callback_received_at'] = callback_received_at
    try:
        signal.check()
        if item.model in magnific.MODELS:
            return advance_magnific(item, signal=signal, owner=owner, dependencies=deps)
        if item.model in magnific.VIDEO_MODELS:
            return advance_magnific_video(item, signal=signal, owner=owner, dependencies=deps)
        if deps.mock():
            if deps.now() - item.created_at <= 6000:
                return {'kind': 'pending', 'item': item}
            return _terminal(item, {'status': 'succeeded', 'url': item.poster}, deps, signal, owner, provider)
        if item.candidate_task_ids:
            return _best_of(item, deps, signal, owner, provider)
        is_omnihuman = is_provider_model(item.model, 'omnihuman')
        if is_omnihuman and deps.now() - (item.submitted_at or item.created_at) >= OMNIHUMAN_TASK_LIFETIME_MS:
            return _terminal(item, {'status': 'failed', 'error': omnihuman.EXPIRED, 'cost_basis': cost_basis.BILLING_UNCONFIRMED,
                **_with_records(item, provider_errors.local('omnihuman', 'expired', omnihuman.EXPIRED, task_id=item.task_id))},
                deps, signal, owner, {})
        is_omni = is_provider_model(item.model, 'omni')
        if is_omni and (model_definition(item.model) or {}).get('interactionsBackend') == 'gemini':
            return _terminal(item, {'status': 'failed', 'error': 'This historical Omni interaction used the retired Gemini API and cannot be polled on Vertex. Contact the team to recover its output.'}, deps, signal, owner, provider)
        is_higgsfield = is_provider_model(item.model, 'higgsfield')
        get_status = deps.get_omnihuman if is_omnihuman else deps.get_omni if is_omni else deps.get_higgsfield if is_higgsfield else deps.get_video
        result = get_status(item.task_id, signal=signal)
        if (item.cancellation_state in ('requested', 'uncertain') and
                (result.get('providerError') or {}).get('httpStatus') in (404, 410)):
            raise IOError('Cancellation outcome is still unknown: provider record unavailable.')
        provider.update(coordinator.provider_timestamps(result))
        if result['status'] == 'cancelled':
            return _terminal(item, {'status': 'cancelled'}, deps, signal, owner, provider)
        if result['status'] == 'failed':
            blocked, message = (result.get('moderationBlocked'), result.get('error') or 'Generation failed.') if is_omni or is_omnihuman else _moderation(result.get('error'))
            if blocked and not is_omni and not is_omnihuman and not is_higgsfield:
                message = _learned_message(item, [result]) or message
            return _terminal(item, {'status': 'failed', 'error': message, 'moderation_blocked': blocked, **_failed_cost(item, [result]),
                                    **_with_records(item, result.get('providerError'))}, deps, signal, owner, provider)
        if result['status'] != 'succeeded':
            return _pending(item, deps, signal, owner, {key: value for key, value in provider.items() if key != 'callback_received_at'}, 8000 if is_higgsfield else 5000)
        updates = {'status': 'succeeded'}
        if is_omni:
            if not result.get('videoBase64'):
                return _terminal(item, {'status': 'failed', 'error': 'Omni reported success but returned no video.',
                                        **_with_records(item, _local_record(item, 'no_video', phase='task'))}, deps, signal, owner, provider)
            saved = None
            for attempt in range(2):
                signal.check()
                try:
                    saved = deps.save_base64(result['videoBase64'], 'webm' if 'webm' in (result.get('mimeType') or '') else 'mp4', f'{item.id}/{uuid4().hex}', _metadata(item))
                    break
                except Exception:
                    if attempt == 0:
                        signal.wait(1000)
            # Preserve completed provider work for a storage retry. Never label
            # an ephemeral provider URL as a durably saved production master.
            if saved is None:
                raise IOError('Video generated but durable storage is unavailable.')
        else:
            url = result.get('url') or result.get('videoUrl')
            if not url:
                # A task reported done is billed; its tokens say how much, else whether it was is unconfirmed.
                cost = _token_cost(item, [result])
                return _terminal(item, {'status': 'failed', 'error': 'Provider reported success but returned no video.',
                                        **(_billed_failed(cost) if cost else {'cost_basis': cost_basis.BILLING_UNCONFIRMED}),
                                        **_with_records(item, _local_record(item, 'no_video', phase='task'))}, deps, signal, owner, provider)
            if is_omnihuman:
                item, expired = _omnihuman_output(item, deps, owner)
                if item is None:
                    return {'kind': 'raced'}
                if expired:
                    return _terminal(item, {'status': 'failed', 'error': OMNIHUMAN_DOWNLOAD_FAILED, **_billed_failed(),
                        **_with_records(item, _local_record(item, 'output_link_expired', phase='download'))},
                        deps, signal, owner, provider)
            signal.check()
            try:
                save = deps.save_omnihuman_video if is_omnihuman else deps.save_url
                saved = save(url, video_extension(result), f'{item.id}/{uuid4().hex}', _metadata(item))
            except Exception as error:
                if is_omnihuman and isinstance(error, MediaTooLargeError):
                    return _terminal(item, {'status': 'failed', 'error': OMNIHUMAN_TOO_LARGE, **_billed_failed(),
                        **_with_records(item, _local_record(item, 'output_too_large', error, phase='download'))},
                        deps, Cancellation(30000), owner, provider)
                # The provider finished the task: its own tokens price the billed failure.
                return _download_error(item, deps, owner, OMNIHUMAN_DOWNLOAD_FAILED if is_omnihuman else DOWNLOAD_ABANDONED,
                    window_ms=OMNIHUMAN_DOWNLOAD_WINDOW_MS if is_omnihuman else GIVE_UP_MS, error=error,
                    cost=_token_cost(item, [result]))
            updates.update(_token_cost(item, [result]))
        updates.update(url=saved['url'], aspect_ratio=saved.get('aspectRatio') or item.aspect_ratio)
        return _terminal(item, updates, deps, Cancellation(30000) if is_omnihuman else signal, owner, provider)
    except Exception as error:
        return _poll_error(item, deps, owner, error)
