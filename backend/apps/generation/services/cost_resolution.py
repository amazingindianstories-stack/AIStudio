"""Settle Seedance jobs whose billing is unconfirmed from ModelArk's own task records (the scheduler's video_costs slot).

A failed or cancelled Seedance row keeps its estimate as billing_unconfirmed (or cancelled_billing_unconfirmed) when
Veevee could not tell whether ModelArk billed it: the poller gave up, the output never arrived, a candidate was
cancelled. ModelArk keeps each task's final status and usage, so this pass asks it again (get-task) for a few rows at a
time and settles a row once every task it ran has ended:

    every task failed                     not_billed, cost 0 (ModelArk bills no failed task)
    tasks succeeded (the rest failed)     billed_failed, priced from the succeeded tasks' reported tokens
    a task still queued or running        unchanged; checked again later
    a task cancelled, expired or unknown  unchanged; ModelArk does not document whether these bill

Each row is checked at most once per RECHECK_MS and only for WINDOW_MS after it was created, so the pass stays bounded.
The update compares the row's cost and basis, so a concurrent delete or correction wins.
"""
import json
import logging

from django.db.models import Q

from apps.common.leases import now_ms
from apps.generation import cost_basis, provider_cost
from apps.generation.model_registry import MODEL_REGISTRY, capability
from apps.generation.models import Generation
from apps.generation.realtime import publish_best_effort
from .pricing import seedance_token_cost

logger = logging.getLogger('veevee.generation')

WINDOW_MS = 15 * 24 * 60 * 60 * 1000
RECHECK_MS = 60 * 60 * 1000
BATCH = 20


def seedance_models():
    return [model['name'] for model in MODEL_REGISTRY if model.get('provider') == 'byteplus']


def select(now, limit=BATCH):
    return list(Generation.objects.filter(model__in=seedance_models(), cost_basis__in=cost_basis.UNCONFIRMED,
                                          status__in=('failed', 'cancelled'), task_id__isnull=False,
                                          created_at__gte=now - WINDOW_MS)
                .filter(Q(cost_checked_at__isnull=True) | Q(cost_checked_at__lte=now - RECHECK_MS))
                .order_by('created_at', 'id')[:limit])


def task_ids(item):
    """Every task the row ran, or None when that is not known. The poller records them when a job ends; a row from
    before that which may have been a best-of (whose finished candidates were cleared) cannot be settled."""
    usage = item.provider_usage if isinstance(item.provider_usage, dict) else {}
    recorded = usage.get('taskIds')
    if isinstance(recorded, list) and recorded and all(isinstance(value, str) and value for value in recorded):
        return recorded
    if item.candidate_task_ids or not maybe_best_of(item):
        return [item.task_id, *(item.candidate_task_ids or [])]
    return None


def maybe_best_of(item):
    """Whether this job may have run several candidates (apps.generation.services.executor.video_best_of)."""
    return bool(capability(item.model, 'videoBestOf') and item.reference_images and not item.draft_task_id)


def settlement(item, results):
    """The cost fields for these task results, or None while the row cannot be settled exactly."""
    statuses = [str(result.get('providerStatus') or '').lower() for result in results]
    if any(status not in ('succeeded', 'failed') for status in statuses):
        return None
    if all(status == 'failed' for status in statuses):
        return {'cost_cents': 0, 'cost_basis': cost_basis.NOT_BILLED}
    tokens = [provider_cost.billed_tokens(result) for result, status in zip(results, statuses) if status == 'succeeded']
    if None in tokens:
        return None
    cost = seedance_token_cost(item, tokens)
    if cost is None:
        return None
    return {'cost_cents': cost, 'cost_basis': cost_basis.BILLED_FAILED, 'provider_usage': {'tokens': tokens}}


def resolve(item, *, get_video, signal, now):
    """Ask ModelArk about one row's tasks and settle it when they allow; returns 'settled', 'pending' or 'unknown'."""
    results, ids = [], task_ids(item)
    if ids is None:
        Generation.objects.filter(pk=item.id, cost_basis=item.cost_basis).update(cost_checked_at=now)
        return 'unknown'
    for task_id in ids:
        signal.check()
        try:
            results.append(get_video(task_id, signal=signal))
        except Exception as error:
            if getattr(error, 'status', None) in (404, 410):
                results.append({'providerStatus': 'missing'})
                continue
            raise
    updates = settlement(item, results)
    stamp = {'cost_checked_at': now}
    if updates is None:
        Generation.objects.filter(pk=item.id, cost_basis=item.cost_basis).update(**stamp)
        return 'pending' if any(result.get('status') in ('queued', 'running') for result in results) else 'unknown'
    if 'provider_usage' in updates:
        updates['provider_usage'] = {**updates['provider_usage'], 'taskIds': ids}
    changed = Generation.objects.filter(pk=item.id, cost_basis=item.cost_basis, cost_cents=item.cost_cents).update(
        **updates, **stamp, updated_at=max(now, item.updated_at + 1))
    if changed:
        current = Generation.objects.filter(pk=item.id).first()
        if current is not None:
            publish_best_effort(current)
        logger.info(json.dumps({'event': 'generation_cost_resolved', 'version': 1, 'generationId': str(item.id),
                                'costBasis': updates['cost_basis'], 'before': item.cost_cents, 'after': updates['cost_cents']}))
    return 'settled' if changed else 'raced'


def resolve_unconfirmed(*, now=None, signal, select_rows=None, get_video=None):
    """One bounded pass; returns counts by outcome."""
    now = now_ms() if now is None else now
    if get_video is None:
        from apps.generation.providers.seedance import get_video_task as get_video
    counts = {'checked': 0, 'settled': 0, 'pending': 0, 'unknown': 0, 'raced': 0, 'errors': 0}
    for item in (select_rows or select)(now):
        signal.check()
        counts['checked'] += 1
        try:
            counts[resolve(item, get_video=get_video, signal=signal, now=now)] += 1
        except Exception:
            # A provider or transport error leaves the row for the next pass; stop this one rather than hammer it.
            signal.check()
            counts['errors'] += 1
            Generation.objects.filter(pk=item.id, cost_basis=item.cost_basis).update(cost_checked_at=now)
            break
    return counts
