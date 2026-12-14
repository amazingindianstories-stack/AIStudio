"""Stored generation cost estimates and provider-reported reconciliation."""
import math
from apps.common.javascript import number, truthy
from apps.generation import provider_cost
from apps.generation.model_registry import model_definition, capability
from apps.generation.providers.openai_image import image_size
from apps.generation.providers.seedream import seedream_size


def read_pricing():
    from apps.admin_dashboard.queries import price_rows
    return price_rows()


def compute_cost(input, pricing, at=None):
    """The enqueue estimate in cents. ByteDance models price from the dated provider rate table at ``at`` (the job's
    creation time; now for a quote); every other provider from the pricing rows."""
    definition = model_definition(input['model']) or {}
    if provider_cost.priced(input['model']):
        return bytedance_estimate(input, definition, at)
    rows = {row['model']: row for row in pricing}
    row = rows.get(definition.get('pricingKey', input['model']))
    if not row:
        return 0
    options = (input.get('submissionInput') or {}).get('generationOptions', {})
    if row['unit'] == 'per_second':
        duration = input.get('duration') or 0
        factors = capability(input['model'], 'resolutionPriceFactors', None) or {'480p': .44, '720p': 1, '1080p': 2.46}
        cents = row['unitCostCents'] * duration * factors.get(input.get('resolution'), 1)
    else:
        if truthy(input.get('hasReferenceImage')):
            row = rows.get(definition.get('imageToImagePricingKey', input['model'] + ' · image-to-image'), row)
        if definition.get('provider') == 'openai':
            # GPT Image: the pixels of the exact size sent over 1024x1024, times the job's stored quality relative to
            # the high-quality base row (no stored quality = high).
            width, height = map(int, image_size(input.get('resolution') or '1K', input.get('aspectRatio') or '1:1', input['model']).split('x'))
            quality = (input.get('submissionInput') or {}).get('quality')
            factor = width * height / (1024 * 1024) * capability(input['model'], 'qualityPriceFactors')[quality or 'high']
        elif capability(input['model'], 'generationControls', None):
            dimensions = options.get('dimensions')
            tier = ('2K' if dimensions['width'] * dimensions['height'] > 1048576 else '1K') if dimensions else input.get('resolution', '1K')
            # cloud.google.com/model-garden/pricing, Nano Banana [5], read 2026-12-14:
            # 1120/1680/3780/11340 output image tokens = 4/6/12/35 cents. Preserve existing 1K/2K/4K estimates.
            factor = {'1K': 1, '2K': 1.5, '4K': 3, '8K': 8.75}.get(tier, 1)
        else:
            factor = {'1K': 1, '1080p': 1, '2K': 1.5, '4K': 3}.get(input.get('resolution'), 1) if capability(input['model'], 'imagePriceScalesWithResolution', True) is not False else 1
        cents = row['unitCostCents'] * factor
        layers = (input.get('submissionInput') or {}).get('layers')
        if layers and definition.get('provider') == 'gemini':
            # Google bills each decomposed raster layer as a separate output image (cloud.google.com/vertex-ai/generative-ai/pricing).
            outputs = input.get('outputImages') or layers.get('maxImages') or 1
            cents *= outputs
    # One query per enabled search type at the '<pricing key> · search' row; Google chooses the actual query count.
    if options.get('search') in ('web', 'image', 'webAndImage'):
        search = rows.get(f"{definition.get('pricingKey', input['model'])} · search")
        cents += (search['unitCostCents'] / 1000 if search else 0) * (2 if options['search'] == 'webAndImage' else 1)
    return math.floor(cents + .5)


def bytedance_estimate(input, definition, at):
    model = input['model']
    if definition['provider'] == 'seedream':
        width, height = input.get('width'), input.get('height')
        if not width or not height:
            width, height = map(int, seedream_size(input.get('resolution', '2K'), input.get('aspectRatio', '1:1')).split('x'))
        layers = (input.get('submissionInput') or {}).get('layers')
        # Layer decomposition bills every returned image (base plus layers): the reserved maximum, each held at the
        # requested size's tier (a layer is never larger than its base image).
        outputs = input.get('outputImages') or (layers['maxImages'] if layers else 1)
        return provider_cost.seedream_cost(model, sizes=[(width, height)] * outputs, inputs=input.get('referenceCount', 0), at=at)
    if definition['provider'] == 'omnihuman':
        return provider_cost.omnihuman_estimate(model, duration=input.get('duration'), at=at)
    # Frames, Edit, Extend and a draft's final take the input's ratio, which the estimate does not know.
    adaptive = input.get('draftTaskId') or input.get('firstFrame') or input.get('videoTaskMode') in ('edit', 'extend')
    return provider_cost.seedance_estimate(model, resolution=input.get('resolution'), duration=input.get('duration'),
                                           ratio=None if adaptive else input.get('aspectRatio'),
                                           video_input=bool(input.get('referenceVideos')), at=at)


def seedance_token_cost(item, tokens, at=None):
    """Cents ModelArk bills a Seedance row for its tasks' reported tokens, or None when a count is unusable. A draft's
    final is billed at the video-input rate when its draft had a reference clip (the final copies the draft's clips)."""
    return provider_cost.seedance_cost(item.model, resolution=item.resolution, tokens=tokens,
                                       video_input=bool(item.reference_videos),
                                       at=at if at is not None else job_time(item))


def job_time(item):
    """The moment a job's rates are read at: when it was sent to the provider, else when it was created."""
    return item.submitted_at or item.created_at


# OpenAI bills GPT Image 2.5/2.6 per token class (developers.openai.com/api/docs/pricing, read 2026-11-12). Text output is
# not billed, and the Images API usage has no cached-input field, so the cached rates never apply to these calls.
OPENAI_TOKEN_RATES = ('text input', 'image input', 'image output')


def openai_token_cost(model, usage, pricing):
    """Cents for one GPT Image call: its reported text input, image input and image output tokens, each at its
    per-million rate. The generation worker reads stored prices only, so a rate nobody has saved yet comes from the
    defaults. None when the usage or a rate is unusable; the enqueue estimate then stays."""
    from apps.admin_dashboard.default_pricing import DEFAULT_PRICING
    def count(container, key):
        value = container.get(key) if isinstance(container, dict) else None
        return value if type(value) is int and value >= 0 else None
    if not isinstance(usage, dict):
        return None
    input_total, output_total = count(usage, 'input_tokens'), count(usage, 'output_tokens')
    if input_total is None or output_total is None:
        return None
    details = usage.get('input_tokens_details')
    text_in, image_in = count(details, 'text_tokens'), count(details, 'image_tokens')
    if text_in is None or image_in is None or text_in + image_in != input_total:
        # Without a consistent split, bill all input at the higher image-input rate rather than undercount.
        text_in, image_in = 0, input_total
    image_out = count(usage.get('output_tokens_details'), 'image_tokens')
    if image_out is None or image_out > output_total:
        image_out = output_total
    key = (model_definition(model) or {}).get('pricingKey', model)
    stored = {row['model']: row for row in pricing}
    defaults = {row['model']: row for row in DEFAULT_PRICING}
    rates = []
    for name in OPENAI_TOKEN_RATES:
        row = stored.get(f'{key} · {name}') or defaults.get(f'{key} · {name}')
        if not row or row['unit'] != 'per_million_tokens' or type(row['unitCostCents']) not in (int, float) or row['unitCostCents'] < 0:
            return None
        rates.append(row['unitCostCents'])
    return math.floor((text_in * rates[0] + image_in * rates[1] + image_out * rates[2]) / 1000000 + .5)


def kling_units_to_cents(units):
    if units is None or isinstance(units, str) and not units.strip():
        return None
    value = number(units)
    return math.floor(value * .35 + .5) if math.isfinite(value) and value >= 0 else None

