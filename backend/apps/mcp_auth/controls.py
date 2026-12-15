"""Spend, rate and concurrency checks the MCP tools run before they create a paid generation row.

A paid tool submits like this, so the checks and the row share one transaction and one per-user lock:

    from django.db import transaction
    from apps.mcp_auth import controls

    controls.check_rate(principal, 'calls')                      # every tool call
    decision = controls.price_decision(principal, cost_cents)    # 'submit' / 'quote' / 'confirm'
    with transaction.atomic():
        controls.admit_paid_submission(principal, cost_cents)    # raises BudgetExceeded / RateLimited / ConcurrencyLimit
        generation = submit(..., **principal.origin_fields())

Spend is the sum over agent-created rows in the trailing 24 hours of each row's user price (its provider cost plus the
model's margin; apps.generation.cost_basis), reconciled when the provider reported usage, otherwise the estimate.
Rows the provider certainly did not bill (``cost_basis.FREE``) cost nothing; rows whose billing is unconfirmed, and
rows deleted since (their tombstones), count. Amounts are estimator cents.
"""
import math
from contextlib import contextmanager
from dataclasses import dataclass

from django.db import connection
from django.db.models import Sum

from apps.common.leases import now_ms
from apps.generation import cost_basis
from . import policy

ACTIVE_STATUSES = ('queued', 'running')
FREE_COST_BASIS = cost_basis.FREE
SEEDANCE_25 = 'Seedance 2.5'


class ControlRefusal(Exception):
    code = None

    def __init__(self, message, *, retry_after_seconds=None):
        super().__init__(message)
        self.message, self.retry_after_seconds = message, retry_after_seconds


class BudgetExceeded(ControlRefusal):
    code = 'BUDGET_EXCEEDED'


class RateLimited(ControlRefusal):
    code = 'RATE_LIMITED'


class ConcurrencyLimit(ControlRefusal):
    code = 'CONCURRENCY_LIMIT'


@dataclass(frozen=True)
class RateResult:
    allowed: bool
    count: int
    limit: int
    retry_after_seconds: int


def dollars(cents):
    return f'${cents / 100:,.2f}'


def hit(bucket, limit, window_seconds, *, now=None, weight=1, retain_seconds=0):
    """Count one event (``weight`` credits) in a fixed window and report whether it is within ``limit``.

    ``retain_seconds`` keeps the row past the window for counters that are read back later (``ratelimits``)."""
    now = now_ms() if now is None else now
    width = window_seconds * 1000
    start = now - now % width
    with connection.cursor() as cursor:
        cursor.execute('''INSERT INTO mcp_rate_windows (bucket, window_start, count, expires_at) VALUES (%s, %s, %s, %s)
            ON CONFLICT (bucket, window_start) DO UPDATE SET count = mcp_rate_windows.count + EXCLUDED.count
            RETURNING count''', [bucket, start, weight, start + max(width, retain_seconds * 1000)])
        count = cursor.fetchone()[0]
    return RateResult(count <= limit, count, limit, max(1, math.ceil((start + width - now) / 1000)))


def check_rate(principal, name, *, now=None):
    """Apply a per-grant limit from ``policy.RATE_LIMITS`` ('calls', 'paid_minute', 'paid_day', 'uploads')."""
    limit, window = policy.RATE_LIMITS[name]
    result = hit(f'{name}:{principal.token_id}', limit, window, now=now)
    if not result.allowed:
        raise RateLimited(f'Too many {"paid calls" if name.startswith("paid") else "calls"}. Retry in {result.retry_after_seconds} s.',
                          retry_after_seconds=result.retry_after_seconds)
    return result


def check_credits(principal, kind, *, now=None):
    """Spend the credits of one board API call (``policy.BOARD_COSTS[kind]``) from the grant's window.

    Returns the ``RateResult`` (the response headers report it); an exhausted window raises ``RateLimited``,
    and the refused call still counts, so a client that ignores Retry-After does not get a free retry."""
    limit, window = policy.BOARD_CREDITS
    result = hit(f'board:{principal.token_id}', limit, window, now=now, weight=policy.BOARD_COSTS[kind])
    if not result.allowed:
        raise RateLimited(f'Board API credits used up. Retry in {result.retry_after_seconds} s.',
                          retry_after_seconds=result.retry_after_seconds)
    return result


def counted_cents(cost_basis_value, price_cents):
    """What one agent-created row adds to ``spent_cents``: nothing if the provider certainly did not bill it,
    otherwise its user price."""
    return 0 if cost_basis_value in FREE_COST_BASIS else price_cents or 0


def _generation_cents(rows):
    return rows.exclude(cost_basis__in=FREE_COST_BASIS).aggregate(total=Sum(cost_basis.PRICE))['total'] or 0


def _agent_rows(model, now):
    return model.objects.filter(created_via__in=policy.AGENT_ORIGINS, created_at__gt=now - policy.DAY_MS)


def spent_cents(user_id, *, token_id=None, now=None):
    """Generation spend plus, for a user (or an Agents tab grant), the agent's model token cost in the trailing day.
    A deleted job keeps counting through its tombstone."""
    from apps.agents.limits import llm_spend_cents
    from apps.agents.models import AgentGrant
    from apps.generation.models import DeletedGenerationCost, Generation
    now = now_ms() if now is None else now
    rows, deleted = _agent_rows(Generation, now), _agent_rows(DeletedGenerationCost, now)
    if token_id is None:
        return (_generation_cents(rows.filter(user_id=user_id)) + _generation_cents(deleted.filter(user_id=user_id))
                + llm_spend_cents(user_id=user_id, now=now))
    spent = _generation_cents(rows.filter(mcp_token_id=token_id)) + _generation_cents(deleted.filter(mcp_token_id=token_id))
    return spent + (llm_spend_cents(grant_id=token_id, now=now) if AgentGrant.objects.filter(pk=token_id).exists() else 0)


def global_spent_cents(*, now=None):
    """Every user's agent spend in the trailing day: agent-origin generations plus all model token cost."""
    from apps.agents.limits import llm_spend_cents
    from apps.generation.models import DeletedGenerationCost, Generation
    now = now_ms() if now is None else now
    return (_generation_cents(_agent_rows(Generation, now)) + _generation_cents(_agent_rows(DeletedGenerationCost, now))
            + llm_spend_cents(now=now))


def active_jobs(user_id):
    """Queued or running agent jobs. Depth maps are left out: they cannot be cancelled and wait for the single GPU
    worker, and ``DEPTH_QUEUE_LIMIT`` already bounds them."""
    from apps.generation.models import Generation
    return (Generation.objects.filter(user_id=user_id, created_via__in=policy.AGENT_ORIGINS, status__in=ACTIVE_STATUSES)
            .exclude(kind='depth').count())


def price_decision(principal, cost_cents):
    """'confirm' at or above $1 whatever the auto-approve amount; else 'submit' at or below it, otherwise 'quote'."""
    if cost_cents >= principal.caps.confirm_at_cents:
        return 'confirm'
    return 'submit' if cost_cents <= principal.caps.auto_approve_cents else 'quote'


def admit_paid_submission(principal, cost_cents, *, now=None):
    """Lock the user's agent budget and refuse a submission that would pass a cap or limit.

    Call inside ``transaction.atomic()`` and create the generation row in the same transaction, so parallel
    calls for one user serialize and cannot overshoot. The paid-submission rate counters roll back with it.
    """
    if not connection.in_atomic_block:
        raise RuntimeError('admit_paid_submission must run inside the transaction that creates the row')
    now = now_ms() if now is None else now
    user_id = principal.user.id
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ['mcp-budget:' + str(user_id)])
    caps = principal.caps
    running = active_jobs(user_id)
    if running >= caps.active_jobs:
        raise ConcurrencyLimit(f'You have {running} agent jobs running (limit {caps.active_jobs}). Wait for one to finish.')
    user_spent = spent_cents(user_id, now=now)
    if user_spent + cost_cents > caps.user_daily_cap_cents:
        raise BudgetExceeded(f'This {dollars(cost_cents)} job would pass your {dollars(caps.user_daily_cap_cents)} daily agent limit '
                             f'({dollars(user_spent)} used in the last 24 hours). Try again later or ask an admin.')
    token_spent = spent_cents(user_id, token_id=principal.token_id, now=now)
    if token_spent + cost_cents > caps.token_daily_cap_cents:
        raise BudgetExceeded(f'This {dollars(cost_cents)} job would pass this connection\'s {dollars(caps.token_daily_cap_cents)} daily limit '
                             f'({dollars(token_spent)} used in the last 24 hours). Try again later or raise the limit in Veevee Settings.')
    check_rate(principal, 'paid_minute', now=now)
    check_rate(principal, 'paid_day', now=now)
    return {'userSpentCents': user_spent, 'tokenSpentCents': token_spent, 'activeJobs': running}


@contextmanager
def hold_slot(principal, *, now=None):
    """Bound concurrent waiting calls per grant (``policy.HOLDS_PER_TOKEN``); slots expire if a process dies."""
    now = now_ms() if now is None else now
    bucket = f'hold:{principal.token_id}'
    claimed = None
    with connection.cursor() as cursor:
        for slot in range(policy.HOLDS_PER_TOKEN):
            cursor.execute('''INSERT INTO mcp_rate_windows (bucket, window_start, count, expires_at) VALUES (%s, %s, 1, %s)
                ON CONFLICT (bucket, window_start) DO UPDATE SET count = 1, expires_at = excluded.expires_at
                WHERE mcp_rate_windows.expires_at <= %s RETURNING window_start''', [bucket, slot, now + policy.HOLD_TTL_MS, now])
            if cursor.fetchone() is not None:
                claimed = slot
                break
    if claimed is None:
        raise ConcurrencyLimit(f'This connection already has {policy.HOLDS_PER_TOKEN} calls waiting. Wait for one to return.')
    try:
        yield claimed
    finally:
        with connection.cursor() as cursor:
            cursor.execute('UPDATE mcp_rate_windows SET expires_at = 0 WHERE bucket = %s AND window_start = %s', [bucket, claimed])
