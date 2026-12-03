"""Correct the recorded provider cost of generations written before the dated rate table, where it can be done exactly.

Dry run by default: it prints what each category would change and why other rows were left alone. ``--apply`` writes,
one row per transaction, and keeps every change in generation_cost_adjustments (the row's cost, basis and usage before
and after, under the run's id); ``--revert RUN_ID --apply`` puts a run's rows back where nobody has changed them since.
Rerunning is safe: a row with an applied adjustment is never adjusted again until that run is reverted.

Only rows written before this release are read (price_margin_bps is null: the generation_user_price trigger stamps a
margin on every row inserted after migration 0015), and a row is changed only when its new cost is certain:

    seedance_25_1080p   Seedance 2.5 1080p jobs were reconciled at the 720p token rates. ModelArk bills whole frames
                        (width x height / 1024 tokens each), and the stored cost (the old rate, half up) pins the
                        reported tokens to a range narrower than one frame, so it pins the frame count. The row is
                        repriced at the 1080p rate only when every frame count and output size consistent with the
                        stored cost gives the same cents.
    seedream_55_tiers   Seedream 5.5 outputs were priced flat at the 1K rate. The stored cost and the base and layer
                        sizes pin each possible reference count; the row is repriced at the pixel tiers only when every
                        consistent count (and every aspect ratio at the row's resolution) gives the same cents.
    seedance_estimate   Seedance jobs that never reconciled kept the old per-second placeholder estimate (2.0 always).
                        A job without a reference clip, with its resolution and length recorded, gets the token
                        estimate this release records for the same request; it stays ``estimated``. A clip's length
                        is not recorded, so those rows are left alone.
    not_billed          Failed jobs the provider certainly did not bill: it refused every submission with a 4xx other
                        than 408, the request never left Veevee, or a single Seedance task reported ``failed``. Cost 0.
    billing_unconfirmed Other failed ByteDance jobs keep their estimate (re-estimated as above when it can be), labelled
                        as unconfirmed so the totals show them apart; the billing resolver (cost_resolution) settles the
                        recent Seedance ones.

The old rates are read from the pricing rows those jobs were priced with (the published list prices when a row is
missing). The new ones come from the rate table at each job's own time. Production runs it as a release step.

Examples:
    python backend/manage.py reconcile_generation_costs
    python backend/manage.py reconcile_generation_costs --apply
    python backend/manage.py reconcile_generation_costs --revert <run id> --apply
"""
import itertools
import json
import math
from collections import Counter
from fractions import Fraction
from uuid import UUID, uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.common.leases import now_ms
from apps.generation import cost_basis, provider_cost, provider_errors, seedance_specs
from apps.generation.model_registry import capability, model_definition
from apps.generation.models import Generation, GenerationCostAdjustment
from apps.generation.providers.seedream import SEEDREAM_SIZES
from apps.generation.services.cost_resolution import maybe_best_of
from apps.generation.services.deadline import NOT_SENT_MESSAGE
from apps.generation.services.pricing import job_time

FIELDS = ('cost_cents', 'cost_basis', 'provider_usage')
# The list prices the old pricing rows were seeded with, for a database that never stored them.
OLD_DEFAULTS = {'Seedance 2.5 · per-token': 1070, 'Seedance 2.5 · per-token (video input)': 640,
                'Seedream 5.5': 2000, 'Seedream 5.5 · input image': 800}


# Seedance models whose unreconciled rows are re-estimated (2.0 Mini rows ran on another provider model).
REESTIMATED = {'seedance', 'seedance-25'}


class Skip(Exception):
    """This row cannot be corrected exactly; the message says why."""


def old_rates():
    from apps.admin_dashboard.models import Pricing
    stored = {row.model: row.unit_cost_cents for row in Pricing.objects.filter(model__in=OLD_DEFAULTS)}
    return {key: Fraction(str(stored.get(key, default))) for key, default in OLD_DEFAULTS.items()}


def unique(values, what):
    values = set(values)
    if len(values) != 1:
        raise Skip(f'{what} is ambiguous ({len(values)} possible costs)')
    return values.pop()


def token_range(cents, rate):
    """Every token count the old ``floor(rate * tokens / 1e6 + .5)`` could have turned into ``cents`` (one token of
    slack each side for the old float arithmetic)."""
    low = math.ceil((cents - Fraction(1, 2)) * 1_000_000 / rate) - 1
    high = math.floor((cents + Fraction(1, 2)) * 1_000_000 / rate) + 1
    return max(low, 0), high


def frame_tokens(pixels, low, high):
    """Token counts in [low, high] that a whole number of frames of this size bills (a frame is pixels / 1024 tokens,
    rounded either way when that is not whole)."""
    per_frame = Fraction(pixels, 1024)
    counts = set()
    for frames in range(math.ceil(low / per_frame), math.floor(high / per_frame) + 2):
        counts.update(value for value in (math.floor(frames * per_frame), math.ceil(frames * per_frame)) if low <= value <= high)
    return counts


def adaptive(item):
    """Whether the output size was the provider's choice rather than the recorded ratio's."""
    return bool(item.draft_task_id) or item.video_task_mode in ('edit', 'extend')


def seedance_25_1080p(item, old):
    if maybe_best_of(item) or item.candidate_task_ids:
        raise Skip('may have been a best-of (its candidates were summed separately)')
    video = bool(item.reference_videos)
    rate = old['Seedance 2.5 · per-token (video input)' if video else 'Seedance 2.5 · per-token']
    low, high = token_range(item.cost_cents, rate)
    sizes = seedance_specs.SIZES_25['1080p']
    candidates = [sizes[item.aspect_ratio]] if item.aspect_ratio in sizes and not adaptive(item) else sizes.values()
    tokens = {count for width, height in candidates for count in frame_tokens(width * height, low, high)
              if provider_cost.half_up(count * rate / 1_000_000) == item.cost_cents}
    if not tokens:
        raise Skip('no whole number of frames gives the stored cost')
    rates = provider_cost.Rates(item.model, job_time(item))
    cost = unique((provider_cost.seedance_cost(item.model, resolution='1080p', tokens=[count], video_input=video, rates=rates)
                   for count in tokens), 'the token count')
    return {'cost_cents': cost, 'cost_basis': cost_basis.RECONCILED, 'provider_usage': item.provider_usage}


def reestimate(item):
    """This release's estimate for a Seedance row without a reference clip, or None when the row does not record
    everything it needs."""
    if item.reference_videos or type(item.duration) is not int or item.duration <= 0:
        return None
    return provider_cost.seedance_estimate(item.model, resolution=item.resolution, duration=item.duration,
                                           ratio=None if adaptive(item) else item.aspect_ratio, video_input=False,
                                           rates=provider_cost.Rates(item.model, job_time(item)))


def seedance_estimate(item, old):
    if item.reference_videos:
        raise Skip('the reference clip length is not recorded')
    cost = reestimate(item)
    if cost is None:
        raise Skip('the output length is not recorded')
    return {'cost_cents': cost, 'cost_basis': cost_basis.ESTIMATED, 'provider_usage': item.provider_usage}


def seedream_55_tiers(item, old):
    sizes = SEEDREAM_SIZES.get(item.resolution)
    if not sizes:
        raise Skip(f'unknown resolution {item.resolution!r}')
    layers = item.layers if isinstance(item.layers, list) else []
    layer_sizes = [(layer.get('width'), layer.get('height')) for layer in layers if isinstance(layer, dict)]
    if len(layer_sizes) != len(layers) or not all(type(side) is int and side > 0 for size in layer_sizes for side in size):
        raise Skip('a layer has no recorded size')
    outputs = 1 + len(layers)
    limit = capability(item.model, 'maxReferenceImages', 10)
    refs = [count for count in range(limit + 1)
            if math.floor((outputs * old['Seedream 5.5'] + count * old['Seedream 5.5 · input image']) / 1000 + Fraction(1, 2)) == item.cost_cents]
    if not refs:
        raise Skip('the stored cost does not match the old flat price')
    rates = provider_cost.Rates(item.model, job_time(item))
    bases = [tuple(map(int, value.split('x'))) for value in sizes.values()]
    cost = unique((provider_cost.seedream_cost(item.model, sizes=[base, *layer_sizes], inputs=count, rates=rates)
                   for base, count in itertools.product(bases, refs)), 'the reference count or size')
    return {'cost_cents': cost, 'cost_basis': cost_basis.ESTIMATED, 'provider_usage': item.provider_usage}


def refused(item):
    """Every submission was answered with a 4xx other than 408 and none was accepted."""
    if item.task_id or str(item.provider_status or '').startswith('SUBMISSION_'):
        return False
    responses = item.provider_responses if isinstance(item.provider_responses, list) else []
    if any(isinstance(entry, dict) and entry.get('uncertainSubmission') for entry in responses):
        return False
    records = provider_errors.records(responses)
    return bool(records) and all(record.get('phase') in ('create', 'finalize') and type(record.get('httpStatus')) is int
                                 and 400 <= record['httpStatus'] < 500 and record['httpStatus'] != 408 for record in records)


def failed_cost(item, old):
    free = {'cost_cents': 0, 'cost_basis': cost_basis.NOT_BILLED, 'provider_usage': item.provider_usage}
    if refused(item) or (not item.task_id and item.error == NOT_SENT_MESSAGE):
        return 'not_billed', free
    single = provider_cost.reconciles_from_tokens(item.model) and item.task_id and not item.candidate_task_ids and not maybe_best_of(item)
    if single and item.provider_status == 'failed':
        return 'not_billed', free
    try:
        cost = reestimate(item) if (model_definition(item.model) or {}).get('id') in REESTIMATED else None
    except ValueError:
        cost = None
    return 'billing_unconfirmed', {'cost_cents': item.cost_cents if cost is None else cost,
                                   'cost_basis': cost_basis.BILLING_UNCONFIRMED, 'provider_usage': item.provider_usage}


def candidates():
    """(category, rows, plan) per correction; ``plan(item, old)`` returns (category, after) or raises Skip."""
    adjusted = GenerationCostAdjustment.objects.filter(reverted_at__isnull=True).values('generation_id')
    rows = Generation.objects.filter(price_margin_bps__isnull=True).exclude(id__in=adjusted).order_by('created_at', 'id')
    by_id = lambda wanted: [model['name'] for model in _registry() if model.get('id') in wanted]
    priced = [model['name'] for model in _registry() if provider_cost.priced(model['name'])]
    return [
        ('seedance_25_1080p', rows.filter(model__in=by_id({'seedance-25'}), resolution='1080p', status='succeeded',
                                          cost_basis=cost_basis.RECONCILED, provider_usage__isnull=True),
         lambda item, old: ('seedance_25_1080p', seedance_25_1080p(item, old))),
        ('seedream_55_tiers', rows.filter(model__in=by_id({'seedream-5-5'}), status='succeeded', cost_basis=cost_basis.ESTIMATED,
                                          provider_usage__isnull=True),
         lambda item, old: ('seedream_55_tiers', seedream_55_tiers(item, old))),
        ('seedance_estimate', rows.filter(model__in=by_id(REESTIMATED), status='succeeded', cost_basis=cost_basis.ESTIMATED),
         lambda item, old: ('seedance_estimate', seedance_estimate(item, old))),
        ('failed', rows.filter(model__in=priced, status='failed', cost_basis=cost_basis.ESTIMATED, cost_cents__gt=0), failed_cost),
    ]


def _registry():
    from apps.generation.model_registry import MODEL_REGISTRY
    return MODEL_REGISTRY


def state(item):
    return {field: getattr(item, field) for field in FIELDS}


class Command(BaseCommand):
    help = 'Correct pre-release ByteDance generation costs where the new cost is certain (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the corrections. Without it nothing is changed.')
        parser.add_argument('--revert', metavar='RUN_ID', help='Put back the rows a run changed (with --apply).')
        parser.add_argument('--show-rows', action='store_true', help='Print one line per row that would change or was skipped.')

    def handle(self, *args, apply, revert, show_rows, **options):
        if revert:
            return self.revert(revert, apply=apply, show_rows=show_rows)
        old = old_rates()
        run_id, now = uuid4(), now_ms()
        changes, skips, delta = Counter(), Counter(), Counter()
        for group, rows, plan in candidates():
            for item in rows.iterator(chunk_size=500):
                try:
                    category, after = plan(item, old)
                except (Skip, ValueError) as reason:
                    skips[f'{group}: {reason}'] += 1
                    if show_rows:
                        self.stdout.write(f'skip   {item.id} {group}: {reason}')
                    continue
                before = state(item)
                if after == before:
                    continue
                if apply and not self.write(item, before, after, category, run_id, now):
                    skips[f'{group}: changed while running'] += 1
                    continue
                changes[category] += 1
                delta[category] += after['cost_cents'] - before['cost_cents']
                if show_rows:
                    self.stdout.write(f'change {item.id} {category}: {before["cost_cents"]} -> {after["cost_cents"]} cents, '
                                      f'{before["cost_basis"]} -> {after["cost_basis"]}')
        self.stdout.write(json.dumps({'mode': 'apply' if apply else 'dry-run', 'runId': str(run_id) if apply and changes else None,
                                      'changed': dict(changes), 'deltaCents': dict(delta), 'skipped': dict(skips)}, indent=2))

    def write(self, item, before, after, category, run_id, now):
        with transaction.atomic():
            changed = Generation.objects.filter(pk=item.id, cost_cents=before['cost_cents'], cost_basis=before['cost_basis'],
                                                price_margin_bps__isnull=True).update(
                **after, updated_at=max(now, item.updated_at + 1))
            if changed:
                GenerationCostAdjustment.objects.create(run_id=run_id, generation_id=item.id, category=category,
                                                        before=before, after=after, applied_at=now)
        return bool(changed)

    def revert(self, run_id, *, apply, show_rows):
        try:
            run_id = UUID(run_id)
        except ValueError:
            raise CommandError('--revert needs a run id (a UUID).')
        adjustments = GenerationCostAdjustment.objects.filter(run_id=run_id, reverted_at__isnull=True).order_by('applied_at', 'generation_id')
        if not adjustments.exists():
            raise CommandError(f'Run {run_id} has no applied adjustments.')
        now, counts = now_ms(), Counter()
        for adjustment in adjustments.iterator(chunk_size=500):
            with transaction.atomic():
                item = Generation.objects.select_for_update().filter(pk=adjustment.generation_id).first()
                if item is None:
                    outcome = 'deleted'
                elif state(item) != adjustment.after:
                    outcome = 'changed since'
                else:
                    outcome = 'reverted'
                    if apply:
                        Generation.objects.filter(pk=item.id).update(**adjustment.before, updated_at=max(now, item.updated_at + 1))
                        GenerationCostAdjustment.objects.filter(pk=adjustment.pk).update(reverted_at=now)
            counts[outcome] += 1
            if show_rows:
                self.stdout.write(f'{outcome} {adjustment.generation_id}')
        self.stdout.write(json.dumps({'mode': 'apply' if apply else 'dry-run', 'runId': str(run_id), 'revert': dict(counts)}, indent=2))
