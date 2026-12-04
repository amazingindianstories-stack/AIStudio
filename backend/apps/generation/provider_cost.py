"""Provider cost of ByteDance jobs (BytePlus ModelArk Seedance and Seedream, BytePlus OmniHuman) from the dated rate
table (admin_dashboard.ProviderRate). The quote, the enqueue estimate, settlement, the billing resolver and the cost
correction command all price through here, so one rate row is the only place a list price lives.

Rates are looked up for the provider model the job runs on: the worker's pinned model (the registry's providerModelEnv)
when it has rates of its own, else the registry model. Each rate key (component, resolution, video input, pixel tier)
uses its latest row effective at the job's own time, so a price change is one new row with a future effective date and
never moves the cost of earlier jobs. To retire or move a pixel tier, re-enter every affected tier at the new date.
A model or key with no rate raises ValueError: an unpriced ByteDance job is refused, never recorded as free.

Rounding: a Seedance or OmniHuman estimate (held before the provider reports usage) rounds up to whole cents; a cost
from provider-reported usage, and a Seedream estimate (every input known up front), rounds half up, once per job.
"""
import math
from fractions import Fraction

from apps.common.leases import now_ms
from apps.generation.model_registry import capability, model_definition, provider_model_id
from apps.generation import seedance_specs

VIDEO_TOKENS, IMAGE_OUTPUT, IMAGE_INPUT, VIDEO_SECONDS = 'video_tokens', 'image_output', 'image_input', 'video_seconds'
COMPONENTS = {VIDEO_TOKENS: 'per_million_tokens', IMAGE_OUTPUT: 'per_image', IMAGE_INPUT: 'per_image', VIDEO_SECONDS: 'per_second'}
# The invoice product each provider bills under (BytePlus bill export "Product" column), for the spend export.
PRODUCTS = {'byteplus': 'ModelArk_video_generation', 'seedream': 'Seedream', 'omnihuman': 'Dreamina OmniHuman'}
# Reference-clip seconds an estimate reserves when the model documents no total limit (Seedance 2.0 accepts 2-15 s).
DEFAULT_INPUT_SECONDS = 15


def provider(model):
    return (model_definition(model) or {}).get('provider')


def priced(model):
    """Whether this model's cost comes from the provider rate table (every ByteDance model)."""
    return provider(model) in PRODUCTS


def reconciles_from_tokens(model):
    return provider(model) == 'byteplus'


def provider_models(model):
    """The provider model ids rates are looked up under, most specific first."""
    definition = model_definition(model) or {}
    return [value for value in dict.fromkeys((provider_model_id(model), definition.get('providerModelId'))) if value]


class Rates:
    """Rates in force at one moment for one model, read once from the table."""

    def __init__(self, model, at=None):
        from apps.admin_dashboard.models import ProviderRate
        self.model, self.at = model, now_ms() if at is None else at
        rows = []
        for candidate in provider_models(model):
            rows = list(ProviderRate.objects.filter(provider_model=candidate, effective_from__lte=self.at).order_by('-effective_from', '-created_at'))
            if rows:
                self.provider_model = candidate
                break
        if not rows:
            raise ValueError(f'{model} has no provider rate. Ask an administrator to add one before generating.')
        self.rows = {}
        for row in rows:
            self.rows.setdefault((row.component, row.resolution, row.video_input, row.max_pixels), row)

    def row(self, component, resolution=None, video_input=None, max_pixels=None):
        row = self.rows.get((component, resolution, video_input, max_pixels))
        if row is None or row.unit != COMPONENTS[component]:
            raise ValueError(f'{self.model} has no {component.replace("_", " ")} rate' + (f' at {resolution}' if resolution else '') + '.')
        return row

    def cents(self, component, resolution=None, video_input=None, max_pixels=None):
        return Fraction(self.row(component, resolution, video_input, max_pixels).unit_cost_cents)

    def tier(self, pixels):
        """The image output rate for one image of this many pixels: the smallest tier that holds it."""
        tiers = sorted((row for (component, _, _, _), row in self.rows.items() if component == IMAGE_OUTPUT and row.unit == 'per_image'),
                       key=lambda row: math.inf if row.max_pixels is None else row.max_pixels)
        row = next((row for row in tiers if row.max_pixels is None or pixels <= row.max_pixels), None)
        if row is None:
            raise ValueError(f'{self.model} has no output rate for a {pixels}-pixel image.')
        return Fraction(row.unit_cost_cents)


def half_up(value):
    return math.floor(value + Fraction(1, 2))


def _video_rates(model, resolution, video_input, at, rates):
    rates = rates or Rates(model, at)
    # Draft tasks are billed as normal 480p video; a draft row is stored at 480p.
    return rates.cents(VIDEO_TOKENS, resolution, False), rates.cents(VIDEO_TOKENS, resolution, True) if video_input else None


def tokens_per_second(model, resolution, ratio):
    width, height = seedance_specs.output_size((model_definition(model) or {}).get('id') == 'seedance-25', resolution, ratio)
    return Fraction(width * height * 24, 1024)


def input_seconds(model):
    limit = capability(model, 'referenceVideoSeconds', None) or {}
    return limit.get('totalMax') or DEFAULT_INPUT_SECONDS


def output_seconds(model, duration):
    """The billed output length in whole seconds: the request's (web JSON sends 5 as 5.0), or (Edit's automatic -1,
    unknown) the longest the model makes."""
    if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
        return math.ceil(duration)
    return (capability(model, 'durationRange', None) or {}).get('max') or 30


def seedance_estimate(model, *, resolution, duration, ratio, video_input, at=None, rates=None):
    """Cents held for one Seedance task before usage is known (rounded up). With a reference clip the task is billed
    at the cheaper video-input rate on input plus output tokens, subject to an unpublished minimum, so the hold is the
    higher of that (with the most input seconds the model accepts) and the output alone at the no-input rate."""
    plain, with_video = _video_rates(model, resolution, video_input, at, rates)
    per_second = tokens_per_second(model, resolution, ratio)
    seconds = output_seconds(model, duration)
    amount = per_second * seconds * plain
    if video_input:
        amount = max(amount, per_second * (seconds + input_seconds(model)) * with_video)
    return math.ceil(amount / 1_000_000)


def valid_tokens(value):
    return type(value) is int and value >= 0


def billed_tokens(result):
    """The tokens ModelArk bills a finished task for (usage.completion_tokens, equal to total_tokens for video), from a
    normalized task result; None when it reported no usable count."""
    for key in ('completionTokens', 'totalTokens'):
        value = result.get(key)
        if type(value) is float and value.is_integer():
            value = int(value)
        if valid_tokens(value):
            return value
    return None


def seedance_cost(model, *, resolution, tokens, video_input, at=None, rates=None):
    """Cents ModelArk bills for these tasks' reported tokens (half up, once), or None when a count is unusable."""
    tokens = list(tokens)
    if not tokens or not all(valid_tokens(value) for value in tokens):
        return None
    plain, with_video = _video_rates(model, resolution, video_input, at, rates)
    return half_up(sum(tokens) * (with_video if video_input else plain) / 1_000_000)


def seedream_inputs(rates, inputs):
    row = rates.row(IMAGE_INPUT)
    return max(0, inputs - row.free_units) * Fraction(row.unit_cost_cents)


def seedream_cost(model, *, sizes, inputs, at=None, rates=None):
    """Cents BytePlus bills for one Seedream call's generated images (each at its own pixel tier) and inputs, half up.
    Every input of a call is known before it is sent, so its estimate is this with the requested size per output."""
    rates = rates or Rates(model, at)
    return half_up(sum((rates.tier(width * height) for width, height in sizes), Fraction(0)) + seedream_inputs(rates, inputs))


def seedream_usage_cost(model, usage, *, at=None, rates=None):
    """Cents for one Seedream call from the usage its response reported (seedream.response_usage): each generated image
    at its own size's tier (the requested size for one the response did not size) plus the inputs, half up. None when
    the response reported no usable image count or an image's size cannot be known."""
    generated = usage.get('generatedImages')
    if not valid_tokens(generated):
        return None
    sizes = [parse_size(value) for value in usage.get('sizes') or []][:generated]
    sizes += [None] * (generated - len(sizes))
    requested = parse_size(usage.get('requestedSize'))
    if None in sizes and requested is None:
        return None
    sizes = [size or requested for size in sizes]
    return seedream_cost(model, sizes=sizes, inputs=usage.get('inputs') or 0, at=at, rates=rates)


def omnihuman_estimate(model, *, duration, at=None, rates=None):
    rates = rates or Rates(model, at)
    seconds = duration if type(duration) is int and duration > 0 else 0
    if not seconds:
        raise ValueError('OmniHuman needs the audio length to price the job.')
    return math.ceil(seconds * rates.cents(VIDEO_SECONDS))


def parse_size(value):
    """'2048x2048' -> (2048, 2048); None when the provider sent no usable size."""
    if not isinstance(value, str):
        return None
    parts = value.lower().split('x')
    if len(parts) != 2 or not all(part.isdigit() and int(part) > 0 for part in parts):
        return None
    return int(parts[0]), int(parts[1])
