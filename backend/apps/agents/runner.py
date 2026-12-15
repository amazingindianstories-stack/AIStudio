"""The Agents tab's run engine: advances one ``agent_runs`` row step by step while the worker holds its lease.

    outcome = advance(run_id, lease=lease, stop=stop)   # called by apps.agents.worker on a pool thread

A run moves queued -> running -> waiting_approval | waiting_jobs | paused_limit -> completed | failed | cancelled.
Every step is journaled in ``agent_run_steps`` before it runs: an ``llm`` step is one Gemini call through
``AgentLoopTransport``; a ``tool`` step is one model function call, dispatched in-process with ``server.dispatch`` as the
run's agent grant and the idempotency key ``<run id>:<step index>``. The next action is always derived from the
journal, so a worker that dies anywhere resumes where it stopped: an ``llm`` step without an outcome is re-issued, and
a ``tool`` step without an outcome is replayed with the same key, which returns the first receipt instead of paying
again.

At every step boundary the runner stops if its lease was lost or the worker is stopping (the run goes back to
``queued``), honours a cancel request, re-checks the grant, drains the inbox, and checks the limits: ``limits.check_step``
(the global ``agentsEnabled`` switch, ``agentMaxStepsPerRun``, the active-time bound, ``agentMaxRunCostCents`` with model
token spend, and the user, grant and global daily caps, all read at call time). A hit goes through
``limits.apply_limit_hit``: the switch or a daily cap always pauses the run, while a per-run bound pauses it the first
time and ends it the second. A paid call whose price would take the run past its cost bound is not
sent: it is journaled with a ``COST_LIMIT`` response, and a second such call after the model was told ends the run. A
paid call that alone costs more than a daily cap, so no wait would ever fit it, is refused the same way with
``BUDGET_EXCEEDED``; the run pauses only for a daily cap the trailing window frees.
Paid tools never wait: after a model turn's calls the run sits in ``waiting_jobs`` until every generation it linked is
terminal, or until the artist sends a message. A
``quote_required`` result parks the run in ``waiting_approval``; once the artist approves (``approve_quote``), the same
step is replayed with the quote token, plus ``confirmedByUser`` at the confirmation amount. The model can never send
either field (``declarations.harness_arguments``). The harness's own ``design_prompt`` tool is a tool step too, but it
never reaches the dispatcher: it is one prompt-design sub-call through the same transport (``apps.agents.design``).
"""
import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.db.models import Q

from apps.authentication.models import User
from apps.common.leases import now_ms
from apps.generation.models import Generation
from apps.generation.services import cancellation
from apps.integrations import google_genai
from apps.integrations.transport import ProviderError
from apps.mcp import errors, paid, server
from apps.mcp.registry import REGISTRY, visible
from apps.mcp.tools.generate import PREPARE
from . import composer, events, grants, limits, media
from .declarations import HARNESS_FIELDS, harness_arguments
from .design import DESIGN_TOOL, design_body, design_brief, read_prompt
from .llm import PART_METADATA
from .loop_llm import AgentLoopTransport, UsageContext, loop_body
from .models import (TERMINAL_RUN_STATUSES, AgentChatAsset, AgentConversation, AgentConversationMessage, AgentInboxMessage,
                     AgentRun, AgentRunStep)

logger = logging.getLogger('veevee.agents')

COST_LIMIT = {'code': 'COST_LIMIT', 'message': 'Nothing was charged: this call would take the run past its spending bound. '
                                               'Suggest a cheaper option or ask the artist.'}
OVER_DAILY_CAP = {'code': errors.BUDGET_EXCEEDED, 'message': 'Nothing was charged: this call alone costs more than a daily '
                                                             'spending limit allows. Suggest a cheaper option or ask the artist.'}
LLM_ATTEMPTS = 3
LLM_RETRY_SECONDS = (2, 10)
RETRYABLE_STATUS = frozenset((408, 429, 500, 502, 503, 504))
HISTORY_MESSAGES = 40                # earlier chat messages a run's first turn sees
RESPONSE_BUDGET = 24_000             # characters of JSON per function response the model sees
SUBMIT_TOOLS = frozenset(('generate_image', 'generate_video', 'upscale_media', 'finalize_draft', 'refine_image'))
ACTIVE_JOBS = cancellation.ACTIVE
PROTOCOL = 'agent-run'
STARTABLE = ('queued', 'waiting_jobs', 'paused_limit')
CANCELLING = object()


@dataclass(frozen=True)
class Action:
    """What the journal says comes next: ``llm`` or ``tool`` (a new step, or ``step`` to replay), ``wait_approval``,
    ``wait_jobs`` or ``complete``."""
    kind: str
    step: object = None
    call: dict = None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


# Run state -------------------------------------------------------------------------------------------------------

def _locked(run_id):
    return AgentRun.objects.select_for_update().get(pk=run_id)


def _set(run, now, **fields):
    """Update the locked run row and the conversation's status."""
    fields['updated_at'] = now
    AgentRun.objects.filter(pk=run.id).update(**fields)
    for key, value in fields.items():
        setattr(run, key, value)
    if 'status' in fields:
        AgentConversation.objects.filter(pk=run.conversation_id).update(status=fields['status'])


def _finish(run_id, status, kind, payload, *, now, **fields):
    with transaction.atomic():
        run = _locked(run_id)
        if run.status in TERMINAL_RUN_STATUSES:
            return run
        drain_inbox(run, run.step_count, now=now)
        _set(run, now, status=status, finished_at=now, pause_reason=None, resume_after=None, **fields)
        events.emit(run.id, kind, payload, now=now)
        return run


def fail(run_id, code, message, *, now=None, **details):
    now = now_ms() if now is None else now
    error = {'code': code, 'message': message, **details}
    _finish(run_id, 'failed', 'failed', error, now=now, error=error)
    return 'failed'


def pause(run_id, reason, resume_after, *, now=None):
    now = now_ms() if now is None else now
    with transaction.atomic():
        run = _locked(run_id)
        if run.status in TERMINAL_RUN_STATUSES:
            return 'finished'
        changed = (run.status, run.pause_reason) != ('paused_limit', reason)
        _set(run, now, status='paused_limit', pause_reason=reason, resume_after=resume_after)
        if changed:
            # A later retry only moves resume_after; the feed shows each pause once.
            events.emit(run.id, 'paused', {'reason': reason, 'resumeAfter': resume_after}, now=now)
    return 'paused'


def requeue(run_id, *, now=None):
    """A graceful stop or a lost lease: the next worker resumes the run from its journal."""
    now = now_ms() if now is None else now
    AgentRun.objects.filter(pk=run_id, status='running').update(status='queued', updated_at=now)
    return 'stopped'


def cancel_requested(run_id):
    """Whether a stop was requested since the run was read; checked again right before each paid model call."""
    return AgentRun.objects.filter(pk=run_id, cancel_requested_at__isnull=False).exists()


def cancel(run, *, now=None, cancel_job=None):
    """Stop the run; with ``cancel_jobs`` also cancel every linked job still queued or running. Jobs that are kept
    finish normally and still land in the library."""
    now = now_ms() if now is None else now
    cancel_job = cancel_job or cancellation.cancel_generation
    jobs = []
    if run.cancel_jobs:
        actor = User.objects.filter(pk=run.user_id).first()
        for identifier in Generation.objects.filter(agent_run_id=run.id, status__in=ACTIVE_JOBS).order_by('created_at', 'id') \
                .values_list('id', flat=True):
            try:
                # Deferred: the generation worker, which holds the provider keys, sends any provider cancel.
                item, message = cancel_job(identifier, actor, defer=True) if actor is not None else (None, 'No owner.')
                jobs.append({'generationId': str(identifier), 'status': getattr(item, 'status', None), 'message': message})
            except cancellation.CancelError as error:
                jobs.append({'generationId': str(identifier), 'status': None, 'message': str(error)})
    _finish(run.id, 'cancelled', 'cancelled', {'cancelJobs': run.cancel_jobs, 'jobs': jobs}, now=now)
    return 'cancelled'


QUOTE_EXPIRED = 'quote_expired'


def _quote_expired(step, now):
    expires = step.result.get('quote', {}).get('expiresAt')
    try:
        return datetime.fromisoformat(expires.replace('Z', '+00:00')).timestamp() * 1000 <= now
    except (AttributeError, ValueError):
        return False


def approve_quote(run_id, user_id, *, step_index=None, now=None):
    """The artist approved the waiting quote: store the approval on the step and queue the run, which replays that
    step with the quote. Returns the run, or None when nothing is waiting for approval (or ``step_index`` differs).
    A quote past its expiry stores no approval: the step is declined as expired and the run queued, so the agent
    asks for a fresh price, and ``QUOTE_EXPIRED`` is returned for the caller to tell the artist."""
    now = now_ms() if now is None else now
    with transaction.atomic():
        run = _locked(run_id)
        step = AgentRunStep.objects.filter(run_id=run.id, kind='tool', outcome='quote_required').order_by('-step_index').first()
        if (run.status != 'waiting_approval' or run.cancel_requested_at is not None or step is None
                or (step_index is not None and step.step_index != step_index)):
            return None
        if _quote_expired(step, now):
            message = 'The price the artist approved had expired; nothing was charged. Ask for a fresh price and the artist will be asked again.'
            result = {**step.result, 'declined': {'reason': 'expired', 'at': now}, 'response': {'code': 'QUOTE_EXPIRED', 'message': message}}
            AgentRunStep.objects.filter(pk=step.pk).update(outcome='quote_declined', result=result)
            _set(run, now, status='queued')
            events.emit(run.id, 'quote_declined', {'stepIndex': step.step_index, 'reason': 'expired'}, now=now)
            return QUOTE_EXPIRED
        result = {**step.result, 'approval': {'by': str(user_id), 'at': now}}
        AgentRunStep.objects.filter(pk=step.pk).update(result=result)
        _set(run, now, status='queued')
        events.emit(run.id, 'quote_approved', {'stepIndex': step.step_index, 'costCents': step.result['quote']['costCents']}, now=now)
        return run


def decline_quote(run_id, reason, *, step_index=None, now=None):
    """The artist declined the waiting quote (``reason`` 'declined'), or sent a new message instead ('message'): the
    step ends without paying, the model is told so, and the run is queued. Returns the run, or None when nothing is
    waiting for approval (or ``step_index`` differs)."""
    now = now_ms() if now is None else now
    with transaction.atomic():
        run = _locked(run_id)
        step = AgentRunStep.objects.filter(run_id=run.id, kind='tool', outcome='quote_required').order_by('-step_index').first()
        if (run.status != 'waiting_approval' or step is None or step.result.get('approval')
                or (step_index is not None and step.step_index != step_index)):
            return None
        message = ('The artist sent a new message instead of approving this cost; nothing was charged. Follow the new message.'
                   if reason == 'message' else 'The artist declined this cost; nothing was charged. Ask before trying again.')
        result = {**step.result, 'declined': {'reason': reason, 'at': now}, 'response': {'code': 'QUOTE_DECLINED', 'message': message}}
        AgentRunStep.objects.filter(pk=step.pk).update(outcome='quote_declined', result=result)
        _set(run, now, status='queued')
        events.emit(run.id, 'quote_declined', {'stepIndex': step.step_index, 'reason': reason}, now=now)
        return run


# The journal -----------------------------------------------------------------------------------------------------

def journal(run_id):
    return list(AgentRunStep.objects.filter(run_id=run_id).order_by('step_index'))


def pending_inbox(run):
    return AgentInboxMessage.objects.filter(run_id=run.id, delivered_at__isnull=True)


def unanswered(run, model_turn):
    """Whether the artist sent a message the model has not answered: still in the inbox, or delivered after its turn."""
    return AgentInboxMessage.objects.filter(run_id=run.id) \
        .filter(Q(delivered_at__isnull=True) | Q(delivered_step__gt=model_turn.step_index)).exists()


def active_jobs(run):
    return list(Generation.objects.filter(agent_run_id=run.id, status__in=ACTIVE_JOBS).order_by('created_at', 'id')
                .values_list('id', flat=True))


def next_action(run, steps):
    if steps and steps[-1].outcome is None:
        return Action(steps[-1].kind, step=steps[-1])
    last = steps[-1] if steps else None
    if last is not None and last.kind == 'tool' and last.outcome == 'quote_required':
        return Action('tool', step=last) if last.result.get('approval') else Action('wait_approval', step=last)
    model_turn = next((step for step in reversed(steps) if step.kind == 'llm'), None)
    if model_turn is None:
        return Action('llm')
    calls = model_turn.result.get('calls') or []
    done = sum(1 for step in steps if step.kind == 'tool' and step.step_index > model_turn.step_index)
    if done < len(calls):
        return Action('tool', call=calls[done])
    if calls:
        # A message from the artist wakes the model while jobs are still running.
        return Action('wait_jobs') if active_jobs(run) and not unanswered(run, model_turn) else Action('llm')
    if model_turn.outcome == 'final' and not unanswered(run, model_turn):
        return Action('complete')
    return Action('llm')


def drain_inbox(run, step_index, *, now=None):
    """Deliver every undelivered inbox message for the run, oldest first, before the step at ``step_index``."""
    now = now_ms() if now is None else now
    with transaction.atomic():
        _locked(run.id)
        rows = list(pending_inbox(run).order_by('created_at', 'id'))
        for row in rows:
            AgentInboxMessage.objects.filter(pk=row.pk).update(delivered_at=now, delivered_step=step_index)
            AgentConversationMessage.objects.create(conversation_id=run.conversation_id, role='user', content=row.content,
                                                    tool_trace={'runId': str(run.id), 'deliveredStep': step_index,
                                                                **({'attachments': row.attachments} if row.attachments else {}),
                                                                **({'composer': row.composer} if row.composer else {})},
                                                    created_at=now)
            events.emit(run.id, 'message_delivered', {'inboxId': str(row.id), 'stepIndex': step_index}, now=now)
    return len(rows)


def _new_step(run, kind, *, now, tool_name=None, result=None):
    """Journal the next step and advance ``step_count`` in one transaction."""
    with transaction.atomic():
        locked = _locked(run.id)
        index = locked.step_count
        step = AgentRunStep.objects.create(
            run_id=run.id, step_index=index, kind=kind, tool_name=tool_name, input_hash='',
            idempotency_key=f'{run.id}:{index}' if kind == 'tool' else None, result=result or {}, started_at=now)
        _set(locked, now, step_count=index + 1)
        call = (result or {}).get('call')
        events.emit(run.id, 'step_started', {'stepIndex': index, 'kind': kind, **({'tool': tool_name} if tool_name else {}),
                                             **({'arguments': shown_arguments(call['args'])} if call else {})}, now=now)
        return step


ARGUMENT_KEYS, ARGUMENT_CHARS, ARGUMENT_ITEMS = 24, 600, 12


def shown_arguments(arguments):
    """A tool call's arguments as the Agents tab shows them in a turn's trace: the first keys, strings cut short and
    lists and objects bounded, so an event stays small."""
    def shown(value, depth=0):
        if isinstance(value, str):
            return value if len(value) <= ARGUMENT_CHARS else value[:ARGUMENT_CHARS] + '…'
        if isinstance(value, list):
            return [shown(item, depth + 1) for item in value[:ARGUMENT_ITEMS]] if depth < 2 else f'{len(value)} items'
        if isinstance(value, dict):
            return {str(key): shown(item, depth + 1) for key, item in list(value.items())[:ARGUMENT_KEYS]} if depth < 2 else '{…}'
        return value if value is None or isinstance(value, (bool, int, float)) else str(value)[:ARGUMENT_CHARS]
    return shown(arguments) if isinstance(arguments, dict) else {}


# Building a step's contents --------------------------------------------------------------------------------------

def history_turns(run):
    """The chat before this run (its first user message included), oldest first."""
    rows = list(AgentConversationMessage.objects.filter(conversation_id=run.conversation_id, created_at__lte=run.created_at,
                                                        role__in=('user', 'assistant'))
                .order_by('-created_at', '-id')[:HISTORY_MESSAGES])
    return [{'role': 'model' if row.role == 'assistant' else 'user', 'parts': [{'text': row.content}] + sent_files(row)}
            for row in reversed(rows) if row.content]


def sent_files(row):
    """The notes a user message was sent with: the files (a run's attachments, or an older chat turn's documents) and
    the composer's mode, model and settings."""
    trace = row.tool_trace if row.role == 'user' and isinstance(row.tool_trace, dict) else {}
    return media.attachment_note(trace.get('attachments') or trace.get('documents')) + composer.note_parts(trace.get('composer'))


def note_parts(notes):
    """The harness's own notes before a model turn: jobs that finished since the model last spoke."""
    jobs = (notes or {}).get('jobs') or []
    if not jobs:
        return []
    listed = '; '.join(f"{job['kind']} {job['id']} {job['status']}" for job in jobs)
    return [{'text': f'Veevee: these jobs finished since your last turn: {listed}. get_generation shows each result.'}]


def rejected_parts(names):
    return [{'text': f'Veevee: {name} is not a tool you can call. Use only the declared tools.'} for name in names]


def merge(turns):
    """Adjacent turns of the same role become one, so roles alternate."""
    merged = []
    for turn in turns:
        if merged and merged[-1]['role'] == turn['role']:
            merged[-1] = {'role': turn['role'], 'parts': merged[-1]['parts'] + turn['parts']}
        else:
            merged.append({'role': turn['role'], 'parts': list(turn['parts'])})
    return merged


def build_contents(run, steps, step):
    """The Gemini contents for the llm ``step``: the chat so far, then each earlier model turn followed by its function
    responses, the harness notes and the inbox messages delivered by then, in the order the model met them."""
    turns = history_turns(run)
    inbox = list(AgentInboxMessage.objects.filter(run_id=run.id, delivered_step__isnull=False)
                 .order_by('delivered_step', 'created_at', 'id'))
    pending, placed = [], 0

    def user_turn(before, notes):
        nonlocal pending, placed
        parts = pending + note_parts(notes)
        while placed < len(inbox) and inbox[placed].delivered_step <= before:
            parts.extend([{'text': inbox[placed].content}] + media.attachment_note(inbox[placed].attachments)
                         + composer.note_parts(inbox[placed].composer))
            placed += 1
        pending = []
        if parts:
            turns.append({'role': 'user', 'parts': parts})

    for earlier in steps:
        if earlier.step_index >= step.step_index:
            break
        if earlier.kind == 'tool':
            if earlier.outcome is not None and earlier.outcome != 'quote_required':
                call = earlier.result['call']
                response = {'name': call['name'], 'response': earlier.result.get('response') or {}}
                if call.get('id'):
                    response['id'] = call['id']
                pending.append({'functionResponse': response})
            continue
        user_turn(earlier.step_index, earlier.result.get('notes'))
        turns.append({'role': 'model', 'parts': earlier.result.get('parts') or []})
        pending.extend(rejected_parts(earlier.result.get('rejected') or []))
    user_turn(step.step_index, step.result.get('notes'))
    return merge([turn for turn in turns if turn['parts']])


def model_response(value):
    """A tool result as the model sees it: never a quote token, and at most ``RESPONSE_BUDGET`` characters of JSON."""
    def clean(item):
        if isinstance(item, dict):
            return {key: clean(child) for key, child in item.items() if key not in ('quoteToken', 'token')}
        if isinstance(item, list):
            return [clean(child) for child in item]
        return item
    cleaned = clean(value if isinstance(value, dict) else {'result': value})
    text = json.dumps(cleaned, ensure_ascii=False, separators=(',', ':'), default=str)
    if len(text) <= RESPONSE_BUDGET:
        return cleaned
    return {'truncated': True, 'json': text[:RESPONSE_BUDGET]}


# LLM steps -------------------------------------------------------------------------------------------------------

def finished_jobs(run, steps):
    """Linked jobs that reached a terminal state and no earlier model turn was told about."""
    told = {job['id'] for step in steps if step.kind == 'llm' for job in (step.result.get('notes') or {}).get('jobs', [])}
    rows = Generation.objects.filter(agent_run_id=run.id).exclude(status__in=ACTIVE_JOBS).order_by('created_at', 'id') \
        .values('id', 'kind', 'status')
    return [{'id': str(row['id']), 'kind': row['kind'], 'status': row['status']} for row in rows if str(row['id']) not in told]


def ask(run, step, body, *, purpose='step'):
    """``(payload, retryable)`` for one Gemini call of the run's step through ``AgentLoopTransport``; ``payload`` is
    None when Gemini gave no answer. The credential is read per call, so a Vertex AI token is always current; reading it
    also checks the Vertex project and location before the transport is pinned to them."""
    try:
        credentials = google_genai.auth_headers()
    except ProviderError:
        return None, True
    transport = AgentLoopTransport(run.model, UsageContext(user_id=run.user_id, grant_id=run.grant_id,
                                                           conversation_id=run.conversation_id, run_id=run.id,
                                                           step_index=step.step_index, purpose=purpose),
                                   thinking_level=run.thinking_level)
    try:
        response = transport.request('POST', transport.endpoint, headers={'Content-Type': 'application/json', **credentials}, body=body)
        if response.ok:
            return response.json(), False
        return None, response.status in RETRYABLE_STATUS
    except ProviderError as error:
        return None, getattr(error, 'code', None) != 'agent_scope'
    except ValueError:
        return None, True


def retry(step, retryable, stop):
    """Count a failed attempt on the step; True after a backoff when it may be tried again (the step keeps no outcome,
    so the next pass re-issues it)."""
    attempts = (step.result.get('attempts') or 0) + 1
    step.result = {**step.result, 'attempts': attempts}
    AgentRunStep.objects.filter(pk=step.pk).update(result=step.result)
    if not retryable or attempts >= LLM_ATTEMPTS:
        return False
    stop.wait(LLM_RETRY_SECONDS[min(attempts, len(LLM_RETRY_SECONDS)) - 1])
    return True


def read_reply(principal, payload):
    """``(parts, calls, rejected, text)`` from a generateContent answer: the model turn to keep, its function calls
    for tools this grant can call, the names of any other calls (dropped), and its visible text."""
    candidates = payload.get('candidates') if isinstance(payload, dict) else None
    content = (candidates[0].get('content') if candidates and isinstance(candidates[0], dict) else None) or {}
    allowed = {spec.name for spec in visible(principal)} | {DESIGN_TOOL}
    parts, calls, rejected, texts = [], [], [], []
    for part in content.get('parts') or []:
        if not isinstance(part, dict):
            continue
        part = {key: value for key, value in part.items() if key in ('text', 'functionCall') or key in PART_METADATA}
        if 'functionCall' in part and 'text' not in part:
            function = part['functionCall'] if isinstance(part['functionCall'], dict) else {}
            name, arguments = function.get('name'), function.get('args', {})
            if name not in allowed or not isinstance(arguments, dict):
                rejected.append(str(name)[:80])
                continue
            call = {'name': name, 'args': arguments, **({'id': function['id']} if isinstance(function.get('id'), str) else {})}
            part['functionCall'] = call
            calls.append(call)
            parts.append(part)
        elif isinstance(part.get('text'), str) and 'functionCall' not in part:
            parts.append(part)
            if not part.get('thought'):
                texts.append(part['text'])
    return parts, calls, rejected, ''.join(texts).strip()


def llm_step(run, principal, action, stop, *, now=now_ms):
    steps = journal(run.id)
    if action.step is None:
        step = _new_step(run, 'llm', now=now(), result={'notes': {'jobs': finished_jobs(run, steps)}})
        for job in step.result['notes']['jobs']:
            events.emit(run.id, 'job_finished', {'generationId': job['id'], 'kind': job['kind'], 'status': job['status'],
                                                 'stepIndex': step.step_index}, now=now())
        steps.append(step)
    else:
        step = action.step
    body = loop_body(principal, build_contents(run, steps, step), run.thinking_level)
    AgentRunStep.objects.filter(pk=step.pk).update(input_hash=digest(body), started_at=now())
    if not google_genai.configured():
        return fail(run.id, 'llm_unconfigured', 'The Agents tab is not configured on this server.')
    if cancel_requested(run.id):
        return None
    payload, retryable = ask(run, step, body)
    if payload is None:
        if retry(step, retryable, stop):
            return None
        return fail(run.id, 'llm_failed', 'The model could not answer. Try again in a few minutes.')
    parts, calls, rejected, text = read_reply(principal, payload)
    if not calls and not rejected and not text:
        return fail(run.id, 'empty_reply', 'The model returned nothing usable.')
    return finish_llm_step(run, step, parts, calls, rejected, text, now=now())


def finish_llm_step(run, step, parts, calls, rejected, text, *, now):
    outcome = 'final' if not calls and not rejected else 'calls'
    with transaction.atomic():
        locked = _locked(run.id)
        result = {**step.result, 'parts': parts, 'calls': calls, 'rejected': rejected, 'text': text}
        AgentRunStep.objects.filter(pk=step.pk).update(status='finished', outcome=outcome, result=result, finished_at=now)
        if text:
            events.emit(run.id, 'assistant_text', {'stepIndex': step.step_index, 'text': text, 'final': outcome == 'final'}, now=now)
        if outcome != 'final':
            return None
        AgentConversationMessage.objects.create(conversation_id=run.conversation_id, role='assistant', content=text,
                                                tool_trace={'runId': str(run.id), 'stepIndex': step.step_index}, created_at=now)
        if unanswered(locked, step):
            return None
        return complete(locked, now=now)


def complete(run, *, now):
    """Finish the locked run unless a message is still waiting in its inbox."""
    with transaction.atomic():
        run = _locked(run.id)
        if run.status in TERMINAL_RUN_STATUSES:
            return 'finished'
        if pending_inbox(run).exists():
            return None
        _set(run, now, status='completed', finished_at=now)
        events.emit(run.id, 'completed', {'steps': run.step_count, 'costCents': run.cost_cents}, now=now)
        return 'completed'


# Tool steps ------------------------------------------------------------------------------------------------------

def with_location(conversation, name, arguments):
    """The model's arguments, plus the chat's default folder (or project) when a tool that places a new job got no
    location. Other tools that take a location (``search_generations``) keep the model's scope."""
    spec = REGISTRY.get(name) if name in SUBMIT_TOOLS else None
    properties = spec.schema().get('properties', {}) if spec is not None else {}
    if not {'folderId', 'projectId'} <= set(properties) or arguments.get('folderId') or arguments.get('projectId'):
        return arguments
    if conversation.default_folder_id:
        return {**arguments, 'folderId': str(conversation.default_folder_id)}
    if conversation.default_project_id:
        return {**arguments, 'projectId': str(conversation.default_project_id)}
    return arguments


def design_step(run, step, stop, *, now=now_ms):
    """The harness's ``design_prompt``: one prompt-design sub-call, answered to the model as ``{'prompt': ...}``."""
    problem, brief = design_brief(step.result['call']['args'])
    if problem is not None:
        return finish_tool_result(run, step, problem['code'], problem, problem['message'], now=now())
    if not google_genai.configured():
        return fail(run.id, 'llm_unconfigured', 'The Agents tab is not configured on this server.')
    if cancel_requested(run.id):
        return None
    payload, retryable = ask(run, step, design_body(brief), purpose=DESIGN_TOOL)
    prompt = read_prompt(payload) if payload is not None else ''
    if prompt:
        return finish_tool_result(run, step, 'ok', {'prompt': prompt}, prompt, ok=True, now=now())
    if retry(step, retryable, stop):
        return None
    failed = {'code': 'DESIGN_FAILED', 'message': 'The prompt could not be designed this time; write the prompt yourself.'}
    return finish_tool_result(run, step, failed['code'], failed, failed['message'], now=now())


def step_call(run, action):
    """The call a tool action dispatches: its journaled call, or the model's call without harness fields and with the
    chat's location."""
    if action.step is not None:
        return action.step.result['call']
    conversation = AgentConversation.objects.get(pk=run.conversation_id)
    model_arguments = {key: value for key, value in action.call['args'].items() if key not in HARNESS_FIELDS}
    return {**action.call, 'args': with_location(conversation, action.call['name'], model_arguments)}


def tool_step(run, principal, action, stop, *, now=now_ms):
    if action.step is None:
        call = step_call(run, action)
        step = _new_step(run, 'tool', now=now(), tool_name=call['name'], result={'call': call})
    else:
        step = action.step
    call, quote = step.result['call'], step.result.get('quote')
    approved = quote is not None and step.result.get('approval') is not None
    arguments = harness_arguments(call['name'], call['args'], idempotency_key=step.idempotency_key,
                                  quote_token=quote['token'] if approved else None,
                                  confirmed=approved and quote['costCents'] >= principal.caps.confirm_at_cents)
    AgentRunStep.objects.filter(pk=step.pk).update(input_hash=digest({'name': call['name'], 'arguments': call['args']}),
                                                   outcome=None, status='started', started_at=now())
    if call['name'] == DESIGN_TOOL:
        return design_step(run, step, stop, now=now)
    try:
        done = asyncio.run(server.dispatch(principal, call['name'], arguments, request_id=f'agent:{run.id}:{step.step_index}',
                                           protocol_version=PROTOCOL, tags={'runId': str(run.id), 'stepIndex': step.step_index}))
    except server.UnknownTool:
        done = None
    return finish_tool_step(run, step, done, now=now())


def finish_tool_step(run, step, done, *, now):
    if done is None:
        outcome, structured, sentence, record = 'UNKNOWN_TOOL', {'code': 'UNKNOWN_TOOL', 'message': 'This tool cannot be used here.'}, '', {}
    else:
        outcome, record = done.outcome, done.call.record
        structured = done.result.structured if done.error is None else done.error.payload()
        sentence = done.result.sentence if done.error is None else done.error.message
    return finish_tool_result(run, step, outcome, structured, sentence, record=record, ok=done is not None and done.error is None,
                              now=now)


def finish_tool_result(run, step, outcome, structured, sentence, *, now, record=None, ok=False):
    """Journal a tool step's outcome: park a quote for approval, or link a submitted job and keep the response."""
    call, record = step.result['call'], record or {}
    with transaction.atomic():
        locked = _locked(run.id)
        if outcome == 'quote_required':
            quote = structured['quote']
            result = {key: value for key, value in step.result.items() if key != 'approval'}
            result['quote'] = {key: quote[key] for key in ('token', 'costCents', 'display', 'expiresAt', 'summary', 'requiresUserConfirmation')}
            AgentRunStep.objects.filter(pk=step.pk).update(status='finished', outcome=outcome, result=result, finished_at=now)
            _set(locked, now, status='waiting_approval')
            events.emit(run.id, 'quote_required', {
                'stepIndex': step.step_index, 'tool': call['name'], 'arguments': call['args'], 'prompt': call['args'].get('prompt'),
                'quote': {key: quote[key] for key in ('costCents', 'display', 'expiresAt', 'summary', 'requiresUserConfirmation')}},
                now=now)
            return 'waiting'
        cost, generation_id = 0, record.get('generationId')
        if call['name'] in SUBMIT_TOOLS and generation_id and ok:
            linked = link_job(locked, generation_id, now=now)
            if linked is not None:
                cost = int(record.get('costCents') or 0)
                events.emit(run.id, 'job_queued', {'generationId': str(generation_id), 'kind': linked, 'tool': call['name'],
                                                   'stepIndex': step.step_index}, now=now)
        AgentRunStep.objects.filter(pk=step.pk).update(status='finished', outcome=outcome, cost_cents=cost, finished_at=now,
                                                       result={**step.result, 'response': model_response(structured)})
        _set(locked, now, cost_cents=locked.cost_cents + cost)
        events.emit(run.id, 'tool_called', {'stepIndex': step.step_index, 'tool': call['name'], 'outcome': outcome, 'ok': ok,
                                            'summary': step_summary(call['name'], structured, sentence)[:300]}, now=now)
    return None


def step_summary(tool, structured, sentence):
    """A tool step's line in the Agents tab: the tool's sentence, except where that sentence is written for the model.
    Submitted work is named plainly in words that stay true once it finishes (its card follows it), and a file the agent
    read says what it did, without the asset id or the note that its text is quoted data."""
    if not isinstance(structured, dict):
        return sentence
    if tool in READ_SUMMARIES and structured.get('kind'):
        return READ_SUMMARIES[tool].get(structured['kind'], sentence)
    generation = structured.get('generation') if structured.get('outcome') == 'running' else None
    if not generation:
        return sentence
    label = generation.get('name') or 'the job'
    return f"{'Queued' if generation.get('status') == 'queued' else 'Started'} {label}."


READ_SUMMARIES = {
    'read_document': {'document': 'Read the document.'},
    'view_media': {'image': 'Looked at the image.', 'video': 'Watched the video.', 'audio': 'Listened to the audio.'},
}


def link_job(run, generation_id, *, now):
    """Link a job this run's grant submitted to the run and the chat; returns its kind the first time, else None."""
    row = Generation.objects.filter(pk=generation_id, mcp_token_id=run.grant_id).values('kind', 'agent_run_id').first()
    if row is None or row['agent_run_id'] not in (None, run.id):
        return None
    Generation.objects.filter(pk=generation_id, agent_run_id__isnull=True).update(agent_run_id=run.id)
    _, created = AgentChatAsset.objects.get_or_create(conversation_id=run.conversation_id, asset_id=generation_id,
                                                      defaults={'source': 'output', 'kind': row['kind'], 'run_id': run.id,
                                                                'created_at': now})
    return row['kind'] if created else None


# The loop --------------------------------------------------------------------------------------------------------

def pending_cents(run, principal, action):
    """What the tool step would spend: its approved quote, or the price of a paid call's arguments (0 when they cannot
    be priced; the dispatch then refuses them without paying)."""
    step = action.step
    if step is not None and step.result.get('quote') is not None and step.result.get('approval') is not None:
        return step.result['quote']['costCents']
    call = step_call(run, action)
    if call['name'] not in PREPARE:
        return 0
    try:
        arguments = REGISTRY[call['name']].validate(harness_arguments(call['name'], call['args']))
        return paid.price_of(PREPARE[call['name']], principal, arguments).cost_cents
    except errors.ToolError:
        return 0


def limit_stop(run, hit, *, now):
    """Record a refused step through ``limits.apply_limit_hit``: the switch or a daily cap pauses the run, a per-run
    bound pauses it the first time and ends it ``failed`` with ``error.code`` ``limit`` the second. The status and its
    event are written together, and the feed shows each pause once (a run paused again for the same reason only moves
    ``resume_after``). Returns the outcome ``advance`` yields."""
    with transaction.atomic():
        before = _locked(run.id)
        if before.status in TERMINAL_RUN_STATUSES:
            return 'finished'
        status = limits.apply_limit_hit(run, hit, now=now)
        AgentConversation.objects.filter(pk=run.conversation_id).update(status=status)
        if status == 'failed':
            drain_inbox(before, before.step_count, now=now)
            events.emit(run.id, 'failed', run.error, now=now)
            return 'failed'
        if (before.status, before.pause_reason) != (status, run.pause_reason):
            events.emit(run.id, 'paused', {'reason': run.pause_reason, 'resumeAfter': run.resume_after}, now=now)
        return 'paused'


def step_verdict(run, principal, action, *, now):
    """``(hit, refused)`` for the next step, read from the admin limits at call time. ``hit`` is the ``LimitHit`` that stops
    the run, else None. ``refused`` is the ``LimitHit`` of a paid call not yet sent that alone would pass the run cost
    bound, or a daily cap no wait frees: the model is then told instead of the run pausing. A step already sent is
    replayed with its key so a job it submitted is never lost, and a replay adds no step to the step limit; every other
    limit still applies to it."""
    replay = action.step is not None
    cost = 0 if action.kind != 'tool' or (replay and action.step.outcome is None) else pending_cents(run, principal, action)
    hit = limits.check_step(run, cost_cents=cost, count_step=not replay, now=now)
    if hit is not None and cost > 0 and (hit.kind == limits.RUN_COST or hit.kind in limits.DAILY_CAPS and hit.resume_after_ms is None):
        refused, hit = hit, limits.check_step(run, count_step=not replay, now=now)
        return hit, refused if hit is None else None
    return hit, None


def refuse_over_bound(run, action, refused, *, now=now_ms):
    """Journal the over-bound call as a tool step the model is told about, without dispatching it. A model that was
    told once and asks again ends the run."""
    over_run = refused.kind == limits.RUN_COST
    response = COST_LIMIT if over_run else OVER_DAILY_CAP
    steps = journal(run.id)
    model_turn = next(step for step in reversed(steps) if step.kind == 'llm')
    if any(step.kind == 'tool' and step.result.get('response') == response and step.step_index < model_turn.step_index
           for step in steps):
        bound = 'its spending bound' if over_run else 'a daily spending limit'
        return fail(run.id, 'limit', f'The run stopped: the model asked again for a paid call past {bound}.',
                    kind='cost' if over_run else refused.kind, now=now())
    step = action.step or _new_step(run, 'tool', now=now(), tool_name=action.call['name'], result={'call': step_call(run, action)})
    return finish_tool_result(run, step, response['code'], response, response['message'], now=now())


def start(run, now):
    """Move a startable run to ``running``; the first time also stamps ``started_at``. ``CANCELLING`` when a stop was
    requested after the run was read, so the caller cancels it instead of starting the step."""
    with transaction.atomic():
        locked = _locked(run.id)
        if locked.cancel_requested_at is not None:
            return CANCELLING
        if locked.status == 'running':
            return locked
        if locked.status not in STARTABLE:
            return None
        resumed = locked.started_at is not None
        _set(locked, now, status='running', pause_reason=None, resume_after=None,
             **({} if resumed else {'started_at': now}))
        events.emit(run.id, 'resumed' if resumed else 'run_started', {}, now=now)
        return locked


def wait_for_jobs(run, now):
    with transaction.atomic():
        locked = _locked(run.id)
        if locked.status == 'waiting_jobs':
            _set(locked, now)
        else:
            _set(locked, now, status='waiting_jobs')
            events.emit(run.id, 'waiting_jobs', {'generationIds': [str(identifier) for identifier in active_jobs(run)]}, now=now)
    return 'waiting'


def wait_for_approval(run, now):
    with transaction.atomic():
        locked = _locked(run.id)
        if locked.status != 'waiting_approval':
            _set(locked, now, status='waiting_approval')
    return 'waiting'


def advance(run_id, *, lease, stop, now=now_ms):
    """Advance the run until it waits, pauses, ends, or must stop; returns why it yielded."""
    principal = None
    while True:
        run = AgentRun.objects.filter(pk=run_id).first()
        if run is None or run.status in TERMINAL_RUN_STATUSES:
            return 'finished'
        if not lease.held or stop.is_set():
            return requeue(run.id, now=now())
        if run.cancel_requested_at is not None:
            return cancel(run, now=now())
        try:
            principal = grants.recheck(principal) if principal is not None else grants.agent_principal(run.grant_id)
        except grants.AgentGrantInvalid as error:
            return fail(run.id, 'grant_invalid', str(error), now=now())
        action = next_action(run, journal(run.id))
        if action.kind == 'wait_approval':
            return wait_for_approval(run, now())
        if action.kind == 'wait_jobs':
            return wait_for_jobs(run, now())
        if action.kind == 'complete':
            outcome = complete(run, now=now())
            if outcome is not None:
                return outcome
            continue
        drain_inbox(run, run.step_count, now=now())
        hit, refused = step_verdict(run, principal, action, now=now())
        if hit is not None:
            return limit_stop(run, hit, now=now())
        started = start(run, now())
        if started is None:
            return 'finished'
        if started is CANCELLING:
            continue
        run = started
        if action.kind == 'llm':
            outcome = llm_step(run, principal, action, stop, now=now)
        elif refused is not None:
            outcome = refuse_over_bound(run, action, refused, now=now)
        else:
            outcome = tool_step(run, principal, action, stop, now=now)
        if outcome is not None:
            return outcome
