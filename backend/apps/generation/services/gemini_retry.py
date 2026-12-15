"""NB3 unbilled retries on the existing delayed queue, with one durable fence per POST.

The budget starts with the first execution and survives dispatches. A missing answer,
process crash, billed answer or incomplete local write leaves the fence closed.
"""
from contextlib import contextmanager
import random
import threading
import time

from django.db import connection, transaction
from apps.common.leases import now_ms
from apps.generation.models import Generation, GeminiImageAttempt
from apps.generation.model_registry import model_definition
from apps.integrations.transport import ProviderError
from . import paid_guard

MAX_RETRIES = 3
BACKOFF_MS = (2000, 5000, 12000)
STATE = threading.local()


def applies(item):
    return (item.kind == 'image' and not getattr(item, 'task_id', None) and
            (model_definition(item.model) or {}).get('providerModelId') == 'gemini-nano-banana-3')


def busy_error(attempt):
    record = attempt.response or {}
    return ProviderError(f"Gemini image error ({record.get('httpStatus', 429)}): {record.get('message', 'Model is busy.')}",
                         status=record.get('httpStatus', 429), provider_response=record, may_have_submitted=False)


def proven_unbilled(attempt):
    record = attempt.response or {}
    return (attempt.state == 'unbilled' and record.get('provider') == 'gemini' and
            record.get('phase') == 'create' and record.get('httpStatus') in (429, 503) and
            record.get('unbilled') is True)


def begin(item, owner, signal):
    """Claim under the generation lease. The prior durable answer, never a caller flag, permits retries."""
    if not connection.get_autocommit():
        raise ValueError('NB3 attempt fence must commit before provider I/O.')
    timestamp = now_ms()
    contract_hash = paid_guard.fingerprint(paid_guard.execution_contract(item))
    with transaction.atomic():
        current = Generation.objects.select_for_update().get(pk=item.id)
        if (current.worker_lease_id != owner or current.status != 'running' or
                current.worker_lease_until <= timestamp or
                paid_guard.fingerprint(paid_guard.execution_contract(current)) != contract_hash):
            raise ValueError('NB3 attempt ownership changed.')
        previous = GeminiImageAttempt.objects.filter(generation=item).order_by('-number').first()
        deadline = timestamp + int(signal.remaining() * 1000)
        number = 1
        if previous:
            if (previous.contract_hash != contract_hash or not proven_unbilled(previous) or
                    previous.retry_at is None):
                raise ValueError('NB3 has no proven unbilled retry authorization.')
            if previous.number > MAX_RETRIES or timestamp >= previous.deadline_at:
                raise busy_error(previous)
            if timestamp < previous.retry_at:
                raise ValueError('NB3 retry is not due.')
            deadline = min(deadline, previous.deadline_at)
            number = previous.number + 1
        attempt = GeminiImageAttempt.objects.create(generation=item, number=number, owner=owner,
            contract_hash=contract_hash, state='claimed', created_at=timestamp, deadline_at=deadline)
    signal.deadline = min(signal.deadline, time.monotonic() + max(0, deadline - now_ms()) / 1000)
    return attempt


@contextmanager
def execution(attempt):
    if getattr(STATE, 'attempt', None):
        raise ValueError('Nested NB3 execution refused.')
    STATE.attempt = attempt
    try:
        yield
    finally:
        STATE.attempt = None


def guarded_retry(item, contract):
    """The paid guard's narrow exception to its original RESERVED claim."""
    attempt = getattr(STATE, 'attempt', None)
    if not attempt or attempt.number == 1:
        return False
    if (attempt.generation_id != item.id or attempt.contract_hash != paid_guard.fingerprint(contract) or
            not GeminiImageAttempt.objects.filter(pk=attempt.id, state='claimed', owner=item.worker_lease_id).exists()):
        raise ValueError('NB3 retry claim mismatch.')
    previous = GeminiImageAttempt.objects.get(generation=item, number=attempt.number - 1)
    if not proven_unbilled(previous) or previous.retry_at is None:
        raise ValueError('NB3 prior attempt was not proven unbilled.')
    return True


def submitting():
    """Called immediately before the NB3 transport. A second or concurrent POST cannot reuse a ticket."""
    attempt = getattr(STATE, 'attempt', None)
    if attempt is None:
        return  # Adapter-only callers have no durable job and retain the existing no-retry behavior.
    with transaction.atomic():
        current = Generation.objects.select_for_update().get(pk=attempt.generation_id)
        if (current.worker_lease_id != attempt.owner or current.status != 'running' or
                current.worker_lease_until <= now_ms() or now_ms() >= attempt.deadline_at or
                paid_guard.fingerprint(paid_guard.execution_contract(current)) != attempt.contract_hash):
            raise ValueError('NB3 POST ownership or deadline changed.')
        if not GeminiImageAttempt.objects.filter(pk=attempt.id, state='claimed').update(state='submitting'):
            raise ValueError('NB3 attempt already submitted.')
    attempt.state = 'submitting'


def answered(record, status):
    attempt = getattr(STATE, 'attempt', None)
    if attempt is None:
        return
    state = 'unbilled' if status in (429, 503) and record.get('unbilled') is True else 'answered'
    if not GeminiImageAttempt.objects.filter(pk=attempt.id, state='submitting').update(state=state, response=record):
        raise ValueError('NB3 answer fence changed.')
    attempt.state, attempt.response = state, record


def schedule(attempt, error, signal):
    """Return a due time, or None to preserve the final busy failure and its copy."""
    if attempt is None or not proven_unbilled(attempt) or attempt.number > MAX_RETRIES or signal.cancelled.is_set():
        return None
    delay = max(BACKOFF_MS[attempt.number - 1] + random.uniform(0, 1000),
                getattr(error, 'retry_after_ms', None) or 0)
    due = now_ms() + int(delay)
    if due >= attempt.deadline_at or time.monotonic() + delay / 1000 >= signal.deadline:
        return None
    if not GeminiImageAttempt.objects.filter(pk=attempt.id, state='unbilled', retry_at__isnull=True).update(retry_at=due):
        raise ValueError('NB3 retry was already scheduled.')
    return due


def responses(item):
    # Generation diagnostics and spend accounting describe the latest outcome. Earlier unbilled
    # responses must not hide a later billed/unknown outcome; the attempt journal keeps all answers.
    latest = GeminiImageAttempt.objects.filter(generation=item).exclude(response=None).order_by('-number').first()
    return [{**latest.response, 'model': item.model}] if latest else []


def failed(attempt, error):
    """No complete provider answer means the outcome is unknown, never retryable."""
    if attempt is None or attempt.state not in ('claimed', 'submitting'):
        return
    from apps.generation import provider_errors
    record = provider_errors.local('gemini', getattr(error, 'code', None) or type(error).__name__,
                                   str(error), phase='create')
    GeminiImageAttempt.objects.filter(pk=attempt.id, state__in=('claimed', 'submitting')).update(
        state='unknown', response=record)
    attempt.state, attempt.response = 'unknown', record
