"""The monthly Create with AI allowance: the most one user may spend on board AI jobs in a calendar month (UTC).

It covers every board AI job: Create with AI, Sidekick turns, Flow steps, Catch up and AI search.
The cap is the admin limit ``boardAiMonthlyCapCents`` (a global default and a per-user override, in estimator cents).
Spend is the sum of the user price of the user's board-created generations since the month began, deleted ones
included through their cost tombstones (``apps.generation.cost_basis``); failed and cancelled jobs, and jobs certainly
not billed, do not count. A job is admitted only if its quoted cost fits in what remains; the check runs
in the submit transaction path, after the idempotency lookup, so a replayed request never trips it.
"""
import datetime

from django.db import connection
from django.db.models import Sum

from apps.common.leases import now_ms
from apps.generation import cost_basis
from apps.generation.models import DeletedGenerationCost, Generation

LIMIT = 'boardAiMonthlyCapCents'
ORIGIN = 'board'


def month_start_ms(now=None):
    moment = datetime.datetime.fromtimestamp((now_ms() if now is None else now) / 1000, datetime.timezone.utc)
    return int(moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def next_month_start_ms(now=None):
    start = datetime.datetime.fromtimestamp(month_start_ms(now) / 1000, datetime.timezone.utc)
    following = (start.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    return int(following.timestamp() * 1000)


def lock(user_id):
    """Serialize one user's allowance checks until the surrounding transaction ends, so concurrent submits cannot overshoot."""
    if not connection.in_atomic_block:
        raise RuntimeError('ai_allowance.lock must run inside the transaction that creates the generation')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', ['board-ai-allowance:' + str(user_id)])


def cap_cents(user_id):
    from apps.admin_dashboard.models import AppSetting, UserLimit
    from apps.admin_dashboard.views import LIMITS, parse
    row = UserLimit.objects.filter(user_id=user_id, key=LIMIT).values_list('value', flat=True).first()
    if row is None:
        row = AppSetting.objects.filter(key=LIMIT).values_list('value', flat=True).first()
    return parse(row, LIMITS[LIMIT])


def spent_cents(user_id, now=None):
    total = 0
    for model in (Generation, DeletedGenerationCost):
        rows = model.objects.filter(user_id=user_id, created_via=ORIGIN, created_at__gte=month_start_ms(now))
        rows = rows.exclude(status__in=('failed', 'cancelled')).exclude(cost_basis__in=cost_basis.FREE)
        total += rows.aggregate(total=Sum(cost_basis.PRICE))['total'] or 0
    return int(total)


def status(user_id, now=None):
    cap, spent = cap_cents(user_id), spent_cents(user_id, now)
    return {'capCents': cap, 'spentCents': spent, 'remainingCents': max(cap - spent, 0), 'resetsAt': next_month_start_ms(now)}


def exceeded(user_id, cost_cents, now=None):
    """The allowance status when a job costing ``cost_cents`` does not fit in what remains, else None."""
    state = status(user_id, now)
    return state if state['spentCents'] + (cost_cents or 0) > state['capCents'] else None
