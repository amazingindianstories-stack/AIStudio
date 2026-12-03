"""Admin views of provider rates, user price margins and recorded ByteDance spend by invoice month.

A provider price change is one new rate row with its effective date (``POST /api/admin/provider-rates``); a row that
is not yet in force can be withdrawn (``DELETE``), one already used for a job cannot. A margin is set per model
(``POST /api/admin/price-policies``) and applies to jobs created afterwards. ``GET /api/admin/provider-spend`` sums
recorded cost by BytePlus product and month in UTC+8, the bill's own month, deleted jobs included, so a monthly invoice
can be checked line by line (``?format=csv`` downloads it).
"""
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.http import HttpResponse

from apps.common.leases import now_ms
from apps.common.responses import log_activity
from apps.canvas.views import body, failure, property_of, reply
from apps.generation import provider_cost
from apps.generation.model_registry import MODEL_REGISTRY
from apps.generation.history_parameters import UUID_TEXT
from .admin_api import admin_gate, node_route, trimmed
from .models import PricePolicy, ProviderRate

MAX_MARGIN_BPS = 100000
MAX_MONTHS = 36
UTC8_MS = 8 * 3600 * 1000


def whole(value):
    """A JSON number that is a whole number, as an int (``body`` parses every number as a float), else None."""
    if type(value) is float and value.is_integer() and abs(value) <= 2 ** 53:
        return int(value)
    return None


def rate_row(row):
    return {'id': str(row.id), 'providerModel': row.provider_model, 'component': row.component, 'resolution': row.resolution,
            'videoInput': row.video_input, 'maxPixels': row.max_pixels, 'unit': row.unit,
            'unitCostCents': format(row.unit_cost_cents.normalize(), 'f'), 'freeUnits': row.free_units,
            'effectiveFrom': row.effective_from, 'sourceUrl': row.source_url, 'notes': row.notes, 'createdAt': row.created_at}


def provider_rate_rows():
    """Every rate row, newest effective date first within a key; ``inForce`` marks the rows quotes use now."""
    now, seen, result = now_ms(), set(), []
    for row in ProviderRate.objects.order_by('provider_model', 'component', 'resolution', 'video_input', 'max_pixels', '-effective_from', '-created_at'):
        item = rate_row(row)
        key = (row.provider_model, row.component, row.resolution, row.video_input, row.max_pixels)
        item['inForce'] = row.effective_from <= now and key not in seen
        if row.effective_from <= now:
            seen.add(key)
        result.append(item)
    return result


def price_policy_rows():
    """Every ByteDance model with its margin (0 when none is set)."""
    policies = {row.model: row for row in PricePolicy.objects.all()}
    names = [model['name'] for model in MODEL_REGISTRY if provider_cost.priced(model['name'])]
    names += [name for name in policies if name not in names]
    return [{'model': name, 'marginBps': policies[name].margin_bps if name in policies else 0,
             'updatedAt': policies[name].updated_at if name in policies else None,
             'notes': policies[name].notes if name in policies else None} for name in names]


def parse_rate(data):
    """A validated ProviderRate from an admin request, or an error message."""
    provider_model, component = trimmed(property_of(data, 'providerModel')), property_of(data, 'component')
    known = {model_id for model in MODEL_REGISTRY if provider_cost.priced(model['name']) for model_id in provider_cost.provider_models(model['name'])}
    if provider_model not in known:
        return None, 'Unknown provider model.'
    if component not in provider_cost.COMPONENTS:
        return None, 'Unknown rate component.'
    resolution, video_input, max_pixels = data.get('resolution'), data.get('videoInput'), data.get('maxPixels')
    if component == provider_cost.VIDEO_TOKENS:
        if not isinstance(resolution, str) or resolution not in ('480p', '720p', '1080p', '4k') or type(video_input) is not bool:
            return None, 'A video token rate needs a resolution and whether it is the video-input rate.'
        max_pixels = None
    else:
        resolution, video_input = None, None
        if component == provider_cost.IMAGE_OUTPUT:
            if max_pixels is not None and ((max_pixels := whole(max_pixels)) is None or max_pixels <= 0):
                return None, 'An image tier needs a positive pixel limit, or none for the top tier.'
        else:
            max_pixels = None
    try:
        cents = Decimal(str(data.get('unitCostCents')))
    except (InvalidOperation, ValueError):
        return None, 'Invalid rate.'
    if not cents.is_finite() or cents < 0 or cents.as_tuple().exponent < -4 or cents >= Decimal('1e10'):
        return None, 'The rate must be zero or more cents, with at most four decimals.'
    free = whole(data.get('freeUnits', 0.0))
    # No date means now, by the server's clock.
    now = now_ms()
    effective = now if data.get('effectiveFrom') is None else whole(data['effectiveFrom'])
    if free is None or free < 0:
        return None, 'Free units must be zero or more.'
    if effective is None or effective < now:
        return None, 'A new rate takes effect now or later; past costs never change.'
    source = trimmed(property_of(data, 'sourceUrl'))
    if not source.startswith('https://'):
        return None, 'Cite the provider page the rate comes from (an https link).'
    notes = trimmed(property_of(data, 'notes')) or None
    return ProviderRate(provider_model=provider_model, component=component, resolution=resolution, video_input=video_input,
                        max_pixels=max_pixels, unit=provider_cost.COMPONENTS[component], unit_cost_cents=cents, free_units=free,
                        effective_from=effective, source_url=source[:2000], notes=notes and notes[:2000]), None


@node_route(['POST', 'DELETE'])
def provider_rates(request):
    actor, refused = admin_gate(request)
    if refused: return refused
    try:
        if request.method == 'DELETE':
            identifier = request.query_params.get('id') or ''
            if not UUID_TEXT.fullmatch(identifier): return reply(request, {'error': 'Rate not found.'}, 404)
            with transaction.atomic():
                row = ProviderRate.objects.select_for_update().filter(pk=identifier).first()
                if row is None: return reply(request, {'error': 'Rate not found.'}, 404)
                if row.effective_from <= now_ms():
                    return reply(request, {'error': 'This rate is already in force and priced jobs; add a new rate instead.'}, 409)
                row.delete()
            log_activity(actor.id, 'admin_provider_rate_withdrawn', rate_row(row))
            return reply(request, {'ok': True, 'providerRates': provider_rate_rows()})
        row, error = parse_rate(body(request))
        if error: return reply(request, {'error': error}, 400)
        row.created_at, row.created_by = now_ms(), actor.id
        try:
            with transaction.atomic():
                row.save(force_insert=True)
        except IntegrityError:
            return reply(request, {'error': 'A rate for this model, tier and date already exists.'}, 409)
        log_activity(actor.id, 'admin_provider_rate_added', rate_row(row))
        return reply(request, {'ok': True, 'providerRates': provider_rate_rows()})
    except Exception: return failure()


@node_route(['POST'])
def price_policies(request):
    actor, refused = admin_gate(request)
    if refused: return refused
    try:
        data = body(request)
        model, margin = property_of(data, 'model'), whole(data.get('marginBps'))
        if not isinstance(model, str) or not provider_cost.priced(model) or (model_definition_name(model) != model):
            return reply(request, {'error': 'Unknown model.'}, 400)
        if margin is None or not 0 <= margin <= MAX_MARGIN_BPS:
            return reply(request, {'error': 'The margin is 0 to 100000 basis points (0% to 1000%).'}, 400)
        notes = trimmed(property_of(data, 'notes')) or None
        previous = PricePolicy.objects.filter(model=model).values_list('margin_bps', flat=True).first()
        PricePolicy.objects.update_or_create(model=model, defaults={'margin_bps': margin, 'notes': notes and notes[:2000],
                                                                    'updated_at': now_ms(), 'updated_by': actor.id})
        log_activity(actor.id, 'admin_price_policy_updated', {'model': model, 'marginBps': margin, 'previousMarginBps': previous or 0})
        return reply(request, {'ok': True, 'pricePolicies': price_policy_rows()})
    except Exception: return failure()


def model_definition_name(model):
    from apps.generation.model_registry import model_definition
    return (model_definition(model) or {}).get('name')


def products():
    """(Veevee model name, invoice product) for every ByteDance model."""
    return [(model['name'], provider_cost.PRODUCTS[model['provider']]) for model in MODEL_REGISTRY if provider_cost.priced(model['name'])]


SPEND = """
WITH jobs AS (
    SELECT model, cost_cents, coalesce(price_cents, cost_cents) AS price_cents, cost_basis, status, false AS deleted,
           coalesce(completed_at, submitted_at, created_at) AS billed_at
    FROM generations WHERE model = ANY(%(models)s) AND coalesce(completed_at, submitted_at, created_at) >= %(since)s
    UNION ALL
    SELECT model, cost_cents, price_cents, cost_basis, status, true, billed_at
    FROM deleted_generation_costs WHERE model = ANY(%(models)s) AND billed_at >= %(since)s
)
SELECT to_char(to_timestamp((billed_at + %(offset)s) / 1000.0) AT TIME ZONE 'UTC', 'YYYY-MM') AS month, model,
       count(*) FILTER (WHERE {billed})::int AS jobs,
       coalesce(sum(cost_cents) FILTER (WHERE {billed}), 0)::int AS cost,
       coalesce(sum(cost_cents) FILTER (WHERE ({billed}) AND deleted), 0)::int AS deleted_cost,
       coalesce(sum(price_cents) FILTER (WHERE {billed}), 0)::int AS price,
       count(*) FILTER (WHERE {unconfirmed})::int AS unconfirmed_jobs,
       coalesce(sum(cost_cents) FILTER (WHERE {unconfirmed}), 0)::int AS unconfirmed_cost,
       count(*) FILTER (WHERE cost_basis = 'not_billed')::int AS not_billed_jobs
FROM jobs GROUP BY 1, 2 ORDER BY 1 DESC, 2
"""


def provider_spend(months=6, now=None):
    """Recorded ByteDance cost by invoice month (UTC+8) and product, with each model's share."""
    from .queries import BILLED, UNCONFIRMED, query
    now = now_ms() if now is None else now
    product_of = dict(products())
    # The first day of the earliest month asked for, in UTC+8.
    local = now + UTC8_MS
    from datetime import datetime, timezone
    day = datetime.fromtimestamp(local / 1000, timezone.utc)
    year, month = day.year, day.month - (months - 1)
    while month <= 0:
        year, month = year - 1, month + 12
    since = int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp() * 1000) - UTC8_MS
    rows = query(SPEND.format(billed=BILLED, unconfirmed=UNCONFIRMED),
                 {'models': list(product_of), 'since': since, 'offset': UTC8_MS})
    grouped = {}
    for row in rows:
        product = product_of[row['model']]
        entry = grouped.setdefault((row['month'], product), {'month': row['month'], 'product': product, 'jobs': 0, 'costCents': 0,
                                                             'deletedCostCents': 0, 'priceCents': 0, 'unconfirmedJobs': 0,
                                                             'unconfirmedCostCents': 0, 'notBilledJobs': 0, 'models': []})
        model = {'model': row['model'], 'jobs': row['jobs'], 'costCents': row['cost'], 'deletedCostCents': row['deleted_cost'],
                 'priceCents': row['price'], 'unconfirmedJobs': row['unconfirmed_jobs'], 'unconfirmedCostCents': row['unconfirmed_cost'],
                 'notBilledJobs': row['not_billed_jobs']}
        entry['models'].append(model)
        for key in ('jobs', 'costCents', 'deletedCostCents', 'priceCents', 'unconfirmedJobs', 'unconfirmedCostCents', 'notBilledJobs'):
            entry[key] += model[key]
    return {'timezone': 'UTC+8', 'months': months, 'since': since,
            'rows': sorted(grouped.values(), key=lambda entry: (entry['month'], entry['product']), reverse=True)}


def spend_csv(report):
    from .queries import csv_cell, csv_line, iso_time
    lines = [csv_line(['month_utc8', 'product', 'model', 'jobs', 'cost_usd', 'deleted_cost_usd', 'price_usd',
                       'unconfirmed_jobs', 'unconfirmed_cost_usd', 'not_billed_jobs'])]
    for entry in report['rows']:
        for model in entry['models']:
            lines.append(csv_line([entry['month'], entry['product'], csv_cell(model['model']), model['jobs'], dollars(model['costCents']),
                                   dollars(model['deletedCostCents']), dollars(model['priceCents']), model['unconfirmedJobs'],
                                   dollars(model['unconfirmedCostCents']), model['notBilledJobs']]))
    response = HttpResponse(''.join(lines), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="veevee-bytedance-spend-{iso_time(now_ms())[:10]}.csv"'
    response['Cache-Control'] = 'no-store'
    return response


def dollars(cents):
    return f'{cents / 100:.2f}'


@node_route(['GET'])
def provider_spend_view(request):
    refused = admin_gate(request)[1]
    if refused: return refused
    try:
        raw = request.query_params.get('months') or '6'
        months = int(raw) if raw.isdigit() else 0
        if not 1 <= months <= MAX_MONTHS: return reply(request, {'error': f'months is 1 to {MAX_MONTHS}.'}, 400)
        report = provider_spend(months)
        if request.query_params.get('format') == 'csv':
            from apps.common.responses import renew_session
            return renew_session(request, spend_csv(report))
        return reply(request, report)
    except Exception: return failure()
