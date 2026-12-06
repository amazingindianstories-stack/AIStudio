#!/usr/bin/env python3
"""Drive a local release rehearsal end to end through the ingress gateway.

Run inside the rehearsal API container:
    python /scripts/release/rehearsal_probe.py <ingress-secret> <user-email>
Prints one PASS/FAIL line per check and exits non-zero on any failure.
"""
import http.client
import io
import json
import os
import sys
import time
import uuid
import zipfile

sys.path[:0] = ['/app']
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.production')
import django  # noqa: E402
django.setup()
from apps.authentication.models import User  # noqa: E402
from apps.authentication.session import sign_session  # noqa: E402
from apps.generation.models import Generation  # noqa: E402
from apps.library.models import GenerationNaming  # noqa: E402
from apps.projects.models import Project  # noqa: E402

SECRET, EMAIL = sys.argv[1], sys.argv[2]
user = User.objects.get(email=EMAIL)
cookie = sign_session(user)
# Use a project with material assets: the worker's asset lookup only runs where assets exist
# (the 2026-10-13 regression hid behind an empty project).
from django.db.models import Count  # noqa: E402
project = Project.objects.annotate(n=Count('assets')).filter(n__gt=0).order_by('-n').first() if hasattr(Project, 'assets') else None
if project is None:
    from apps.assets.models import Asset  # noqa: E402
    busiest = Asset.objects.exclude(project_id=None).values('project_id').annotate(n=Count('id')).order_by('-n').first()
    project = Project.objects.get(pk=busiest['project_id'])
print(f'     project with assets: {project.id}', flush=True)
failures = []


def call(method, path, body=None, headers=None, raw=False, session=None):
    connection_ = http.client.HTTPConnection('127.0.0.1', 18081, timeout=150)
    sent = {'x-veevee-g4-ingress': SECRET, 'Cookie': 'veevee_session=' + (session or cookie), 'Origin': 'https://veevee.ai',
            'Sec-Fetch-Site': 'same-origin', 'X-Forwarded-Proto': 'https'}
    if body is not None:
        sent['Content-Type'] = 'application/json'
    sent.update(headers or {})
    if isinstance(body, bytes):
        sent['Content-Type'] = (headers or {}).get('Content-Type', 'application/octet-stream')
    connection_.request(method, path, body=body if isinstance(body, bytes) else (json.dumps(body) if body is not None else None), headers=sent)
    response = connection_.getresponse()
    data = response.read()
    return response.status, (data if raw else (json.loads(data) if data[:1] in (b'{', b'[') else data)), dict(response.getheaders())


def check(name, condition, detail=''):
    print(('PASS ' if condition else 'FAIL ') + name + ('' if condition else f' — {detail}'), flush=True)
    if not condition:
        failures.append(name)


def ledger(identifier):
    # The API role cannot read the paid ledger (by design); observe it with the local copy's owner.
    import psycopg
    with psycopg.connect(os.environ['REHEARSAL_OBSERVER_URL']) as observer:
        row = observer.execute('SELECT state FROM goal4_preview_paid_budget.jobs WHERE generation_id=%s', [identifier]).fetchone()
    return row[0] if row else None


def wait(identifier, seconds=180):
    deadline = time.time() + seconds
    while time.time() < deadline:
        row = Generation.objects.get(pk=identifier)
        if row.status in ('succeeded', 'failed'):
            return row
        time.sleep(2)
    return Generation.objects.get(pk=identifier)


def enqueue(kind, payload):
    key = {'Idempotency-Key': 'rehearsal-' + uuid.uuid4().hex}
    status, item, _ = call('POST', '/api/generate/' + kind, {**payload, 'projectId': str(project.id)}, key)
    check(f'{payload["model"]}: enqueue accepted', status == 200 and isinstance(item, dict) and item.get('id'), f'{status} {str(item)[:200]}')
    if status != 200:
        return None
    replay_status, replay, _ = call('POST', '/api/generate/' + kind, {**payload, 'projectId': str(project.id)}, key)
    check(f'{payload["model"]}: duplicate submit returns the same job', replay_status == 200 and replay.get('id') == item['id'], str(replay)[:200])
    check(f'{payload["model"]}: ledger reserved by the API', ledger(item['id']) in ('RESERVED', 'ATTEMPTING', 'SUBMITTING'), ledger(item['id']))
    return item['id']


cases = [('image', {'prompt': 'rehearsal: a quiet courtyard at dawn', 'model': 'Nano Banana Pro', 'aspectRatio': '1:1'}, 'image/'),
         ('image', {'prompt': 'rehearsal: a quiet courtyard at dawn', 'model': 'Seedream 5.0 Pro', 'aspectRatio': '1:1', 'resolution': '2K'}, 'image/'),
         ('video', {'prompt': 'rehearsal: a slow pan across a candle-lit hall', 'model': 'Seedance 2.5', 'resolution': '480p', 'draftMode': True, 'duration': 5}, 'video/')]
results = {}
for kind, payload, _ in cases:
    identifier = enqueue(kind, payload)
    if identifier:
        results[payload['model']] = identifier
for model, identifier in results.items():
    row = wait(identifier)
    check(f'{model}: worker completed', row.status == 'succeeded', f'{row.status} {row.error}')
    check(f'{model}: one paid submission claimed', ledger(identifier) == 'SUBMITTING', ledger(identifier))
    check(f'{model}: named', GenerationNaming.objects.filter(generation_id=identifier).exists())
    if row.url:
        status, data, headers = call('GET', row.url, raw=True)
        check(f'{model}: media readable through the API', status in (200, 206) and len(data) > 100, f'{status} {len(data)}')

draft = results.get('Seedance 2.5')
if draft and Generation.objects.get(pk=draft).status == 'succeeded':
    status, final, _ = call('POST', '/api/generate/video/finalize', {'sourceGenerationId': draft})
    check('Seedance 2.5: finalize accepted', status == 200, str(final)[:200])
    if status == 200:
        row = wait(final['id'])
        check('Seedance 2.5 final: completed as native MOV', row.status == 'succeeded' and (row.url or '').endswith('.mov'), f'{row.status} {row.url} {row.error}')
        results['final'] = final['id']

# Magnific upscaling (VEEVEE_MAGNIFIC_UPSCALE): image and video through the gateway, paid guard and worker.
def png_data_uri():
    import base64
    from PIL import Image
    out = io.BytesIO()
    Image.new('RGB', (64, 48), (90, 120, 160)).save(out, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(out.getvalue()).decode()


IMAGE_UPSCALE = {'image': png_data_uri(), 'model': 'Magnific Precision V2', 'projectId': str(project.id),
                 'params': {'model': 'Magnific Precision V2', 'filterNsfw': False, 'scaleFactor': '2x', 'flavor': 'photo', 'sharpen': 7, 'smartGrain': 7, 'ultraDetail': 30}}
if os.environ.get('VEEVEE_MAGNIFIC_UPSCALE') == '1':
    upscales = {}
    status, item, _ = call('POST', '/api/generate/upscale', IMAGE_UPSCALE)
    check('Magnific image: enqueue accepted', status == 200 and isinstance(item, dict) and item.get('id'), f'{status} {str(item)[:200]}')
    if status == 200:
        upscales['Magnific image'] = (item['id'], 'image/', '.png')
    source = Generation.objects.filter(pk=draft).values_list('url', flat=True).first() if draft else None
    check('Magnific video: Seedance draft available as the source', bool(source), draft)
    for model, params in (('Magnific Video Creative', {'resolution': '2k', 'creativity': 0, 'sharpen': 0, 'smartGrain': 0, 'fpsBoost': False, 'flavor': 'vivid', 'outputFormat': 'h264'}),
                          ('Magnific Video Precision', {'resolution': '4k', 'sharpen': 0, 'smartGrain': 0, 'strength': 60, 'fpsBoost': False, 'outputFormat': 'prores_422_hq'}),
                          ('Magnific Video Topaz', {'resolution': '1k', 'enhancementModel': 'starlight_fast_2', 'targetFps': 30, 'frameInterpolation': 'apollo', 'noise': 0})):
        if not source:
            break
        status, item, _ = call('POST', '/api/generate/upscale', {'video': source, 'model': model, 'projectId': str(project.id), 'params': {'model': model, **params}})
        check(f'{model}: enqueue accepted', status == 200 and isinstance(item, dict) and item.get('kind') == 'video', f'{status} {str(item)[:200]}')
        if status == 200:
            check(f'{model}: ledger reserved by the API', ledger(item['id']) in ('RESERVED', 'ATTEMPTING', 'SUBMITTING'), ledger(item['id']))
            check(f'{model}: estimate recorded', isinstance(item.get('costCents'), int) and item['costCents'] > 0, item.get('costCents'))
            upscales[model] = (item['id'], 'video/', '.mov' if params.get('outputFormat') == 'prores_422_hq' else '.mp4')
    status, refused, _ = call('POST', '/api/generate/upscale', {'video': 'https://evil.example/v.mp4', 'model': 'Magnific Video Creative', 'params': {'model': 'Magnific Video Creative'}})
    check('Magnific video: foreign source refused', status == 400, f'{status} {str(refused)[:120]}')
    for name, (identifier, prefix, suffix) in upscales.items():
        row = wait(identifier, seconds=240)
        check(f'{name}: worker completed', row.status == 'succeeded', f'{row.status} {row.provider_status} {row.error}')
        check(f'{name}: one paid submission claimed', ledger(identifier) == 'SUBMITTING', ledger(identifier))
        check(f'{name}: named', GenerationNaming.objects.filter(generation_id=identifier).exists())
        check(f'{name}: native master kept', (row.url or '').endswith(suffix), row.url)
        if row.url:
            status, data, headers = call('GET', row.url, raw=True)
            check(f'{name}: media readable through the API', status in (200, 206) and len(data) > 100, f'{status} {len(data)}')
        results[name] = identifier
else:
    status, refused, _ = call('POST', '/api/generate/upscale', IMAGE_UPSCALE)
    check('Magnific off: gateway refuses upscale', status == 403 and isinstance(refused, dict) and refused.get('code') == 'PREVIEW_PAID_PROVIDER_DISABLED', f'{status} {str(refused)[:160]}')

# Kling images (VEEVEE_KLING): through the gateway, the paid guard's pinned create endpoint and payload, the worker's
# poll and the result download; the key lives only on the generation worker, as in production.
KLING_CASES = (('Kling Image 3.0', {'resolution': '2K', 'aspectRatio': '16:9'}, 3), ('Kling Image 2.1', {'aspectRatio': '1:1'}, 1))
if os.environ.get('VEEVEE_KLING') == '1':
    kling = {}
    for model, extra, _ in KLING_CASES:
        identifier = enqueue('image', {'prompt': 'rehearsal: a lighthouse at dusk', 'model': model, **extra})
        if identifier:
            kling[model] = identifier
    for model, _, cents in KLING_CASES:
        if model not in kling:
            continue
        row = wait(kling[model])
        check(f'{model}: worker completed', row.status == 'succeeded', f'{row.status} {row.error}')
        check(f'{model}: one paid submission claimed', ledger(kling[model]) == 'SUBMITTING', ledger(kling[model]))
        check(f'{model}: provider task kept', bool(row.task_id), row.task_id)
        check(f'{model}: Kling-reported cost recorded', (row.cost_cents, row.cost_basis) == (cents, 'reconciled'), f'{row.cost_cents} {row.cost_basis}')
        check(f'{model}: named', GenerationNaming.objects.filter(generation_id=row.id).exists())
        if row.url:
            status, data, headers = call('GET', row.url, raw=True)
            check(f'{model}: media readable through the API', status in (200, 206) and len(data) > 100, f'{status} {len(data)}')
        results[model] = kling[model]
else:
    status, refused, _ = call('POST', '/api/generate/image', {'prompt': 'rehearsal: a lighthouse at dusk', 'model': 'Kling Image 3.0',
                                                               'projectId': str(project.id)}, {'Idempotency-Key': 'rehearsal-' + uuid.uuid4().hex})
    check('Kling off: enqueue refused as not enabled', status == 409 and isinstance(refused, dict)
          and refused.get('error') == 'Kling Image 3.0 is not enabled. Choose another image model.', f'{status} {str(refused)[:160]}')

done = [identifier for identifier in results.values() if Generation.objects.get(pk=identifier).status == 'succeeded']
if done:
    status, export, _ = call('POST', '/api/history/exports', {})
    check('export created', status in (200, 201) and export.get('id'), f'{status} {str(export)[:200]}')
    if status in (200, 201):
        status, added, _ = call('POST', f'/api/history/exports/{export["id"]}/items', {'ids': done})
        check('export items added', status in (200, 201), f'{status} {str(added)[:200]}')
        status, finalized, _ = call('POST', f'/api/history/exports/{export["id"]}/finalize')
        check('export queued', status in (200, 201, 202), f'{status} {str(finalized)[:200]}')
        deadline, state = time.time() + 180, None
        while time.time() < deadline:
            _, state, _ = call('GET', f'/api/history/exports/{export["id"]}')
            if isinstance(state, dict) and state.get('status') in ('ready', 'failed'):
                break
            time.sleep(2)
        check('export worker built the ZIP', isinstance(state, dict) and state.get('status') == 'ready', str(state)[:300])
        if isinstance(state, dict) and state.get('status') == 'ready':
            status, data, _ = call('GET', f'/api/history/exports/{export["id"]}/download', raw=True)
            if status in (301, 302, 303, 307):
                check('ZIP download', False, f'redirect {status} (filesystem media expected to stream)')
            else:
                names = zipfile.ZipFile(io.BytesIO(data)).namelist()
                check('ZIP contains every item', len(names) == len(done), names)
                check('ZIP keeps native MOV masters', any(name.endswith('.mov') for name in names), names)
                if os.environ.get('VEEVEE_MAGNIFIC_UPSCALE') == '1':
                    check('ZIP keeps Magnific MP4 masters', any(name.endswith('.mp4') for name in names), names)
                print('     zip entries:', names, flush=True)

# Managed portraits (when enabled): a face reference becomes a pool asset in the worker, as the real roles.
status, pool, _ = call('GET', '/api/portraits')
if isinstance(pool, dict) and pool.get('enabled'):
    import hashlib
    from apps.assets.models import ManagedPortraitAsset  # noqa: E402
    face = open('/app/testsupport/data/face_public_domain.jpg', 'rb').read()
    status, session, _ = call('POST', '/api/uploads/init', {'version': 1, 'purpose': 'image-reference', 'contentType': 'image/jpeg',
        'byteSize': len(face), 'filename': 'face.jpg', 'requestKey': uuid.uuid4().hex, 'sha256': hashlib.sha256(face).hexdigest()})
    ready = None
    if status in (200, 201) and session.get('uploadUrl'):
        call('PUT', session['uploadUrl'], face, {'Content-Type': 'image/jpeg', 'Content-Range': f'bytes 0-{len(face) - 1}/{len(face)}'})
        status, ready, _ = call('POST', f'/api/uploads/{session["uploadId"]}/finalize', {'version': 1})
    check('portraits: face reference uploaded', isinstance(ready, dict) and ready.get('referenceId'), str(ready or session)[:200])
    if isinstance(ready, dict) and ready.get('referenceId'):
        identifier = enqueue('video', {'prompt': 'rehearsal: portrait @img1 walks through the hall', 'model': 'Seedance 2.5', 'resolution': '480p',
                                       'draftMode': True, 'duration': 5, 'referenceImages': [{'referenceId': ready['referenceId']}]})
        if identifier:
            row = wait(identifier)
            check('portraits: face video completed', row.status == 'succeeded', f'{row.status} {row.error}')
            check('portraits: one paid submission claimed', ledger(identifier) == 'SUBMITTING', ledger(identifier))
            check('portraits: pool asset is ACTIVE', ManagedPortraitAsset.objects.filter(status='ACTIVE').exists(),
                  list(ManagedPortraitAsset.objects.values_list('status', 'error_code')))
        status, pool, _ = call('GET', '/api/portraits')
        check('portraits: Gallery lists it as ready', any(p.get('state') == 'ready' for p in (pool or {}).get('portraits', [])), str(pool)[:200])
        status, refused, _ = call('POST', '/api/assets/portraits/upload', {'referenceId': ready['referenceId']})
        check('portraits: manual upload refused', status == 410, f'{status} {str(refused)[:120]}')
        status, settings_, _ = call('GET', '/api/admin/portrait-settings')
        check('portraits: admin settings reachable through the gateway', status in (200, 403), status)
else:
    print('     managed portraits off in this rehearsal', flush=True)

def upload(data, purpose, content_type, filename):
    import hashlib
    status, session, _ = call('POST', '/api/uploads/init', {'version': 1, 'purpose': purpose, 'contentType': content_type,
        'byteSize': len(data), 'filename': filename, 'requestKey': uuid.uuid4().hex, 'sha256': hashlib.sha256(data).hexdigest()})
    if status not in (200, 201) or not session.get('uploadUrl'):
        return session
    call('PUT', session['uploadUrl'], data, {'Content-Type': content_type, 'Content-Range': f'bytes 0-{len(data) - 1}/{len(data)}'})
    return call('POST', f'/api/uploads/{session["uploadId"]}/finalize', {'version': 1})[1]


# Audio transcription: the gateway admits it, the API registers the intent in the paid ledger (the worker role sees
# only registered rows), and the worker claims its single Gemini call exactly once.
import struct  # noqa: E402
from testsupport.fake_providers import TRANSCRIPT  # noqa: E402
pcm = b'\x00\x00' * 8000
wav = (b'RIFF' + struct.pack('<I', 36 + len(pcm)) + b'WAVEfmt ' + struct.pack('<IHHIIHH', 16, 1, 1, 8000, 16000, 2, 16)
       + b'data' + struct.pack('<I', len(pcm)) + pcm)
ready = upload(wav, 'audio-reference', 'audio/wav', 'rehearsal.wav')
check('audio: reference uploaded', isinstance(ready, dict) and ready.get('ref'), str(ready)[:200])
if isinstance(ready, dict) and ready.get('ref'):
    status, transcribed, _ = call('POST', '/api/audio/transcribe', {'audioRef': ready['ref'], 'name': 'rehearsal.wav', 'projectId': str(project.id)})
    check('audio: transcript returned through the gateway', status == 200 and isinstance(transcribed, dict) and transcribed.get('transcript') == TRANSCRIPT,
          f'{status} {str(transcribed)[:200]}')
    if status == 200:
        check('audio: one paid submission claimed', ledger(transcribed['id']) == 'SUBMITTING', ledger(transcribed['id']))
        row = Generation.objects.get(pk=transcribed['id'])
        check('audio: saved as a completed history item', (row.status, row.provider_status, row.prompt) == ('succeeded', 'COMPLETED', TRANSCRIPT),
              f'{row.status} {row.provider_status}')
        status, history, _ = call('GET', f'/api/history?kind=audio&limit=5&projectId={project.id}')
        check('audio: listed in the project history', status == 200 and any(item.get('id') == transcribed['id'] for item in history.get('items', [])),
              f'{status} {str(history)[:160]}')

# Agents tab: the agent worker (vr-agent) advances runs the API queues. The probe turns Agents on for a rehearsal admin account
# (a per-user override; a global kill switch is lifted for the probe) and restores both afterwards, then checks one small run
# end to end (queued, advanced to completed, one model-usage row, events read as a feed by cursor) and a second run that is stopped.
from apps.admin_dashboard.models import AppSetting, UserLimit  # noqa: E402
from apps.agents.limits import ENABLED as AGENTS_ENABLED, agents_enabled  # noqa: E402
from apps.agents.models import ACTIVE_RUN_STATUSES, AgentLlmUsage, AgentRun  # noqa: E402
from apps.common.leases import now_ms  # noqa: E402
admin = User.objects.filter(role='admin', is_active=True).order_by('created_at').first()
check('agent: a rehearsal admin account exists in the copy', admin is not None)


def agent_conversation(session, name):
    status, created, _ = call('POST', '/api/agent-conversations', {'op': 'createConversation', 'projectId': str(project.id), 'agentKind': 'image',
                                                                   'name': name}, session=session)
    check(f'agent: {name} conversation created', status == 200 and created.get('conversation', {}).get('id'), f'{status} {str(created)[:160]}')
    return created['conversation']['id'] if status == 200 else None


def agent_follow(session, conversation, run, seconds=90):
    """Read the run's events by cursor, as the Agents tab does, until it reaches a terminal status."""
    after, seen, deadline, feed = 0, [], time.time() + seconds, {}
    while time.time() < deadline:
        status, feed, _ = call('GET', f'/api/agent-conversations/{conversation}/runs/{run}/events?after={after}', session=session)
        if status != 200:
            break
        seen.extend(feed['events'])
        after = feed['nextAfter']
        if feed['run']['status'] in ('completed', 'failed', 'cancelled') and not feed['more']:
            break
        time.sleep(1)
    return feed.get('run', {}), seen


if admin is not None:
    agent_session = sign_session(admin)
    global_row = AppSetting.objects.filter(key=AGENTS_ENABLED).first()
    own_row = UserLimit.objects.filter(user_id=admin.id, key=AGENTS_ENABLED).first()
    own_before = own_row.value if own_row else None
    conversations = []
    try:
        if global_row is not None and global_row.value.strip() == '0':
            AppSetting.objects.filter(key=AGENTS_ENABLED).delete()
        UserLimit.objects.update_or_create(user_id=admin.id, key=AGENTS_ENABLED, defaults={'value': '1', 'updated_at': now_ms()})
        check('agent: Agents enabled for the rehearsal admin account', agents_enabled(admin))
        conversation = agent_conversation(agent_session, 'rehearsal run')
        if conversation:
            conversations.append(conversation)
            status, started, _ = call('POST', f'/api/agent-conversations/{conversation}/runs', {'content': 'A quiet courtyard at dawn'},
                                      session=agent_session)
            run = (started.get('run') or {}).get('id') if isinstance(started, dict) else None
            check('agent: run queued through the gateway', status == 201 and started.get('delivery') == 'run' and run, f'{status} {str(started)[:200]}')
            if run:
                final, seen = agent_follow(agent_session, conversation, run)
                kinds = [event['kind'] for event in seen]
                check('agent: the agent worker advanced the run to completed', final.get('status') == 'completed', f'{final.get("status")} {kinds}')
                check('agent: events streamed in order from run_queued to completed', kinds[:1] == ['run_queued'] and kinds[-1:] == ['completed']
                      and 'assistant_text' in kinds and [event['seq'] for event in seen] == list(range(1, len(seen) + 1)), str(kinds))
                usage = list(AgentLlmUsage.objects.filter(run_id=run).values_list('purpose', 'user_id'))
                check('agent: one agent_llm_usage row for the run', usage == [('step', admin.id)], str(usage))
                check('agent: run kept no paid tool cost', AgentRun.objects.get(pk=run).cost_cents == 0)
        stopped_run = None
        for attempt in range(3):     # the worker could finish a run before the stop lands; a stop that lands first is the check
            stop_conversation = agent_conversation(agent_session, f'rehearsal stop {attempt}')
            if not stop_conversation:
                break
            conversations.append(stop_conversation)
            status, started, _ = call('POST', f'/api/agent-conversations/{stop_conversation}/runs', {'content': 'Another courtyard at dusk'},
                                      session=agent_session)
            stopped_run = (started.get('run') or {}).get('id') if isinstance(started, dict) else None
            if not stopped_run:
                check('agent: second run queued', False, f'{status} {str(started)[:200]}')
                break
            status, stopped, _ = call('POST', f'/api/agent-conversations/{stop_conversation}/runs/{stopped_run}/cancel', {'cancelJobs': False},
                                      session=agent_session)
            if status == 202:
                check('agent: stop requested', bool(stopped.get('run', {}).get('cancelRequestedAt')), str(stopped)[:200])
                final, seen = agent_follow(agent_session, stop_conversation, stopped_run)
                check('agent: the agent worker stopped the second run', final.get('status') == 'cancelled' and [event['kind'] for event in seen][-1:] == ['cancelled'],
                      f'{final.get("status")} {[event["kind"] for event in seen]}')
                check('agent: the stopped run left no active run behind', not AgentRun.objects.filter(conversation_id=stop_conversation,
                                                                                                    status__in=ACTIVE_RUN_STATUSES).exists())
                break
        else:
            check('agent: stop requested', False, 'the run finished before every stop request in three attempts')
    finally:
        for conversation in conversations:
            call('POST', '/api/agent-conversations', {'op': 'deleteConversation', 'id': conversation}, session=agent_session)
        AgentRun.objects.filter(conversation_id__in=conversations, status__in=ACTIVE_RUN_STATUSES).update(status='cancelled', finished_at=now_ms(),
                                                                                                           updated_at=now_ms())
        if own_before is None:
            UserLimit.objects.filter(user_id=admin.id, key=AGENTS_ENABLED).delete()
        else:
            UserLimit.objects.update_or_create(user_id=admin.id, key=AGENTS_ENABLED, defaults={'value': own_before, 'updated_at': now_ms()})
        if global_row is not None and not AppSetting.objects.filter(key=AGENTS_ENABLED).exists():
            AppSetting.objects.create(key=AGENTS_ENABLED, value=global_row.value, updated_at=global_row.updated_at)
allowed = agents_enabled(user)
status, refused, _ = call('POST', f'/api/agent-conversations/{uuid.uuid4()}/runs', {'content': 'x'})
check('agent: unknown conversation answered by Django' if allowed else 'agent: refused where Agents are off for the session',
      status == (404 if allowed else 403), f'{status} {str(refused)[:120]}')

# Admin: admin mutations through the gateway.
check('admin: an admin account exists in the copy', admin is not None)
if admin is not None:
    admin_session = sign_session(admin)
    email = f'rehearsal-{uuid.uuid4().hex[:12]}@example.invalid'
    status, made, _ = call('POST', '/api/admin/users', {'email': email, 'password': 'rehearsal-password', 'name': 'Rehearsal'}, session=admin_session)
    check('admin: user created through the gateway', status == 200 and made.get('user', {}).get('email') == email, f'{status} {str(made)[:160]}')
    if status == 200:
        target = made['user']['id']
        status, edited, _ = call('PATCH', '/api/admin/users', {'id': target, 'name': 'Rehearsal Renamed'}, session=admin_session)
        check('admin: user edited', status == 200 and edited.get('user', {}).get('name') == 'Rehearsal Renamed', f'{status} {str(edited)[:160]}')
        status, limited, _ = call('POST', '/api/admin/user-limits', {'userId': target, 'key': 'maxConcurrentJobs', 'value': 2}, session=admin_session)
        check('admin: user limit changed', (status, limited) == (200, {'ok': True}), f'{status} {limited}')
        status, removed, _ = call('DELETE', f'/api/admin/users?id={target}', session=admin_session)
        check('admin: user deleted', (status, removed) == (200, {'ok': True}), f'{status} {removed}')
    status, data, _ = call('GET', '/api/admin/data', session=admin_session)
    check('admin: dashboard shows the gated operations as off', status == 200 and data.get('operations') == {'runtimeAudit': False, 'higgsfieldToken': False},
          f'{status} {str(data.get("operations") if isinstance(data, dict) else data)[:120]}')
    status, checks, _ = call('GET', '/api/admin/status', session=admin_session)
    check('admin: dependency status reachable', status == 200 and len(checks.get('checks', [])) > 5, f'{status} {str(checks)[:160]}')
    for path in ('/api/admin/audit/runtime', '/api/admin/set-token'):
        status, refused, _ = call('POST', path, {}, session=admin_session)
        check(f'admin: {path} stays closed', status == 403 and refused.get('code') == 'PREVIEW_OPERATION_DISABLED', f'{status} {str(refused)[:120]}')

# MCP service (vr-mcp: the real entrypoint, uvicorn behind the gateway in mcp mode, no provider keys). A personal
# access token for the rehearsal user lists the tools in both protocol eras and runs one paid image through the
# shared paid path (quote, paid guard ledger, generation worker), then is revoked.
async def mcp_probe(raw):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    headers = {'authorization': 'Bearer ' + raw, 'x-veevee-g4-ingress': SECRET}
    async with httpx2.AsyncClient(timeout=30) as http:
        response = await http.post(MCP_URL, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                                   headers={'x-veevee-g4-ingress': SECRET, 'accept': 'application/json, text/event-stream'})
    check('mcp: no bearer token gets 401', response.status_code == 401, response.status_code)
    for mode in ('legacy', '2026-07-28'):
        async with httpx2.AsyncClient(timeout=150, headers=headers) as http, \
                Client(streamable_http_client(MCP_URL, http_client=http), mode=mode) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            check(f'mcp {mode}: read and generate tools listed', {'get_account', 'list_models', 'generate_image'} <= names
                  and 'admin_spend_report' not in names, sorted(names))
            if mode != 'legacy':
                continue
            arguments = {'model': 'nano-banana-pro', 'prompt': 'rehearsal: a quiet courtyard at dawn', 'aspectRatio': '1:1',
                         'projectId': str(project.id), 'wait': False}
            result = await client.call_tool('generate_image', arguments)
            found = result.structured_content or {}
            if not result.is_error and found.get('outcome') == 'quote_required':
                result = await client.call_tool('generate_image', {**found['next']['arguments'], 'confirmedByUser': True})
                found = result.structured_content or {}
            check('mcp: generate_image accepted', not result.is_error and (found.get('generation') or {}).get('id'), str(found)[:300])
            return (found.get('generation') or {}).get('id')


MCP_URL = 'http://vr-mcp:18083/mcp'
if os.environ.get('REHEARSAL_MCP', '1') == '1':
    import asyncio
    from apps.common.leases import now_ms  # noqa: E402
    from apps.mcp_auth import policy, tokens  # noqa: E402
    enabled_before = policy.user_limits(user.id)['enabled']
    policy.set_enabled(user.id, True, now_ms())
    raw, token = tokens.issue(user, 'pat', scopes=['veevee.read', 'veevee.generate'], daily_cap_cents=1000, auto_approve_cents=25,
                              expires_at=now_ms() + policy.DAY_MS, name='release rehearsal')
    try:
        identifier = asyncio.run(mcp_probe(raw))
        if identifier:
            check('mcp: ledger reserved by the MCP service', ledger(identifier) in ('RESERVED', 'ATTEMPTING', 'SUBMITTING'), ledger(identifier))
            row = wait(identifier)
            check('mcp: worker completed the agent job', row.status == 'succeeded', f'{row.status} {row.error}')
            check('mcp: one paid submission claimed', ledger(identifier) == 'SUBMITTING', ledger(identifier))
            check('mcp: agent origin recorded', (row.created_via, str(row.mcp_token_id)) == ('mcp', str(token.id)),
                  f'{row.created_via} {row.mcp_token_id}')
    finally:
        tokens.revoke_family(token.family_id)
        policy.set_enabled(user.id, enabled_before, now_ms())

# Grants on every new table (canvas 0018-0019, agents 0003-0005, generation 0011-0012 add no table): production has no default privileges,
# so each migration grants the runtime roles itself. Read as the copy's owner; the API role's own use is shown by the checks above.
import psycopg  # noqa: E402
NEW_TABLES = ('canvas_board_captions', 'canvas_board_format_payloads', 'agent_grants', 'agent_runs', 'agent_run_steps', 'agent_run_events',
              'agent_inbox', 'agent_chat_assets', 'agent_llm_usage', 'provider_rates', 'price_policies', 'deleted_generation_costs',
              'generation_cost_adjustments', 'generation_price_credits')
with psycopg.connect(os.environ['REHEARSAL_OBSERVER_URL']) as observer:
    roles = {name for (name,) in observer.execute('SELECT rolname FROM pg_roles')}
    for role in ('goal4_green_preview_api', 'goal4_green_preview_worker'):
        if role not in roles:
            print(f'     role {role} is not in this copy: its table grants not checked', flush=True)
            continue
        for table in NEW_TABLES:
            missing = [privilege for privilege in ('SELECT', 'INSERT', 'UPDATE', 'DELETE')
                       if not observer.execute('SELECT has_table_privilege(%s, %s, %s)', [role, table, privilege]).fetchone()[0]]
            check(f'grants: {role} on {table}', not missing, 'missing ' + ', '.join(missing))
    if 'goal4_green_history_writer' in roles:
        for table in NEW_TABLES:
            granted = observer.execute('SELECT has_table_privilege(%s, %s, %s), has_table_privilege(%s, %s, %s)',
                                       ['goal4_green_history_writer', table, 'SELECT', 'goal4_green_history_writer', table, 'INSERT']).fetchone()
            check(f'grants: goal4_green_history_writer reads only {table}', granted == (True, False), str(granted))

print(json.dumps({'failures': failures, 'checked': len(results)}), flush=True)
sys.exit(1 if failures else 0)
