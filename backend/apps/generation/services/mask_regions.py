"""Tagged masks use independent paid jobs, each depending on the previous immutable output."""
import io
from uuid import uuid4

from django.db import connection, transaction
from apps.common.leases import now_ms
from apps.common.responses import log_activity
from apps.generation import cost_basis
from apps.generation.models import Generation
from apps.generation.realtime import publish_best_effort

MAX_REGIONS = 4
MAX_MASK_BYTES = 8 * 1024 * 1024
# A 4K Nano Banana 3 PNG is about 16 MP; larger bases are scaled down before they are sent.
MAX_BASE_BYTES = 64 * 1024 * 1024
MIN_PIXELS = 512 * 512
# The largest Nano Banana 3 output, 8K at 1:1.
MAX_PIXELS = 8192 * 8192


def validate_regions(mask):
    regions = mask.get('regions')
    if not isinstance(regions, list) or not 1 <= len(regions) <= MAX_REGIONS:
        raise ValueError('imageMask.regions must contain 1 to 4 tagged regions.')
    if 'mask' in mask:
        raise ValueError('Use either a single mask or tagged regions.')
    result = []
    for region in regions:
        if not isinstance(region, dict):
            raise ValueError('Each mask region must be an object.')
        clean = {}
        for key, limit in (('tag', 80), ('instruction', 2000), ('mask', 12 * 1024 * 1024)):
            value = region.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError(f'Each region needs {key} text of at most {limit} characters.')
            clean[key] = value.strip()
        if clean['tag'].casefold() in {r['tag'].casefold() for r in result}:
            raise ValueError('Mask region tags must be unique.')
        result.append(clean)
    return result


def validate_images(mask_edit, storage):
    """Validate tagged input before any job exists. Legacy single masks keep their original contract."""
    from PIL import Image, ImageOps

    def read(ref, maximum):
        image = Image.open(io.BytesIO(storage.read_reference_bytes(ref, max_bytes=maximum)['bytes']))
        # Larger pairs are scaled down to the provider's masked-editing limit when each step is sent
        # (providers.gemini.fit_mask_edit). The declared size is refused before any pixels are decoded.
        if not MIN_PIXELS <= image.width * image.height <= MAX_PIXELS or not 1/8 <= image.width / image.height <= 8:
            raise ValueError('Tagged mask edits require a base and masks of 0.26 MP to 67.1 MP, with aspect ratio 1:8 to 8:1.')
        return image

    base = read(mask_edit['baseImage'], MAX_BASE_BYTES)
    base.load()
    base = ImageOps.exif_transpose(base)
    if base.convert('RGBA').getchannel('A').getextrema() != (255, 255):
        raise ValueError('Mask base image must be opaque.')
    for region in mask_edit['regions']:
        mask = read(region['mask'], MAX_MASK_BYTES)
        if mask.format != 'PNG' or mask.size != base.size:
            raise ValueError('Region masks must be lossless PNGs matching the base image dimensions.')
        rgba = mask.convert('RGBA')
        if rgba.getchannel('A').getextrema() != (255, 255):
            raise ValueError('Region masks must be opaque binary black and white.')
        colors = rgba.convert('RGB').getcolors(3)
        if not colors or any(color not in ((0, 0, 0), (255, 255, 255)) for _, color in colors) or not any(color == (255, 255, 255) for _, color in colors):
            raise ValueError('Each region mask needs white editable pixels on a black background.')


def chain(item):
    return (item.submission_input or {}).get('maskChain')


def lock(root):
    # Admission and cancellation serialize on the same chain without holding a DB lock during provider I/O.
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', ['mask-chain:' + str(root)])


def rows(item):
    info = chain(item)
    return Generation.objects.filter(user_id=item.user_id, submission_input__maskChain__rootId=info['rootId']).order_by('created_at', 'id')


def ready(item):
    """Called inside admission's transaction. Never starts after a failed, cancelled or missing predecessor."""
    info = chain(item)
    if not info:
        return True
    lock(info['rootId'])
    if not Generation.objects.filter(pk=item.id, status='queued').exists():
        return False
    previous_id = info.get('previousId')
    if not previous_id:
        return True
    previous = Generation.objects.filter(pk=previous_id, user_id=item.user_id,
        submission_input__maskChain__rootId=info['rootId']).first()
    if previous and previous.status in ('queued', 'running'):
        return False
    if previous and previous.status == 'succeeded' and previous.url:
        return True
    skip_remaining(item, 'A previous region did not finish. This region was skipped.', info['index'])
    return False


def skip_remaining(item, reason, start):
    now = now_ms()
    pending = list(rows(item).filter(status='queued', submission_input__maskChain__index__gte=start))
    for row in pending:
        Generation.objects.filter(pk=row.id, status='queued').update(status='cancelled', cancellation_state='confirmed',
            provider_status='MASK_SKIPPED', error=reason, cost_cents=0, cost_basis=cost_basis.CANCELLED_BEFORE_SUBMISSION,
            completed_at=now, updated_at=max(now, row.updated_at + 1))
        row.refresh_from_db()
        transaction.on_commit(lambda row=row: publish_best_effort(row))


def settle(item):
    if chain(item) and item.status in ('failed', 'cancelled'):
        with transaction.atomic():
            lock(chain(item)['rootId'])
            skip_remaining(item, 'A previous region did not finish. This region was skipped.', chain(item)['index'])


def cancel(item):
    with transaction.atomic():
        lock(chain(item)['rootId'])
        skip_remaining(item, 'Remaining regions were cancelled. Completed outputs were kept.', 0)
    # Synchronous Gemini calls cannot be recalled. A running step retains its output and billing evidence.
    return Generation.objects.get(pk=item.id), 'Remaining regions stopped. Any running region will finish and be kept.'


def base_image(item, fallback):
    info = chain(item)
    if not info or not info.get('previousId'):
        return fallback
    previous = Generation.objects.filter(pk=info['previousId'], user_id=item.user_id,
        submission_input__maskChain__rootId=info['rootId'], status='succeeded').first()
    if not previous or not previous.url:
        raise ValueError('Previous mask region output is unavailable; no edit was submitted.')
    return previous.url


def group(row):
    return (row.user_id, chain(row)['rootId'], row.project_id)


def siblings(items):
    """Every chain step for a page of rows in one indexed query. A step is only summarized beside steps in its own project."""
    chained = [row for row in items if chain(row)]
    groups = {}
    if chained:
        for row in Generation.objects.filter(user_id__in={row.user_id for row in chained},
                submission_input__maskChain__rootId__in={chain(row)['rootId'] for row in chained}).order_by('created_at', 'id'):
            groups.setdefault(group(row), []).append(row)
    return groups


def public_chain(item, groups=None):
    from apps.generation.cost_basis import item_price
    steps = (siblings([item]) if groups is None else groups).get(group(item)) or [item]
    return {'maskChain': chain(item), 'canCancel': any(row.status == 'queued' for row in steps),
        'maskSteps': [{'id': str(row.id), 'tag': chain(row)['tag'], 'instruction': chain(row)['instruction'],
            'status': 'skipped' if row.provider_status == 'MASK_SKIPPED' else row.status,
            'url': row.url, 'priceCents': item_price(row)} for row in steps],
        'imageMask': {'baseImage': steps[0].submission_input['maskEdit']['baseImage'],
            'regions': [{'tag': chain(row)['tag'], 'instruction': chain(row)['instruction'],
                'mask': row.submission_input['maskEdit']['mask']} for row in steps]}}


def persist_chain(result, admit=None):
    from .enqueue import persist
    from .submission import admitted
    from apps.generation.serialization import generation_item
    info = result['submissionInput']['maskEdit']
    identifiers = [result['id'], *[str(uuid4()) for _ in info['regions'][1:]]]
    # The shared transaction includes every paid reservation. Partial registration rolls back the whole chain.
    with transaction.atomic():
        first = None
        for index, region in enumerate(info['regions']):
            values = {**result, 'id': identifiers[index], 'createdAt': result['createdAt'] + index,
                'prompt': result['prompt'] + '\n\nRegion ' + region['tag'] + ': ' + region['instruction'],
                'submissionInput': {**result['submissionInput'],
                    'maskEdit': {'baseImage': info['baseImage'], 'mask': region['mask']},
                    'maskChain': {'rootId': identifiers[0], 'index': index, 'count': len(identifiers),
                        'previousId': identifiers[index - 1] if index else None,
                        'tag': region['tag'], 'instruction': region['instruction'], 'originalPrompt': result['prompt']}}}
            admitted(admit, values)
            row = persist(values)
            log_activity(result['userId'], 'generate', {'id': values['id'], 'kind': values['kind'], 'model': values['model'],
                'costCents': values['costCents']})
            first = first or row
    return generation_item(first)
