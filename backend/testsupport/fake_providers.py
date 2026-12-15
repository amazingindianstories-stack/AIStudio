"""Fake provider network for end-to-end worker tests and local runs.

Only the lowest network layer is replaced: ``HttpTransport._send`` (every
provider adapter, including the BytePlus asset client, below the paid guard's
check in ``HttpTransport.request``) and the provider media fetcher. Everything
above it - the paid guard, the real executor, adapters, payload builders,
persistence, naming and ledger wrappers - runs exactly as in production. Any
request to an unexpected host fails, so nothing can reach a real paid API.

``FakeProviders.handle`` is plain Python (no Django) so the same behaviour backs
in-process tests and the shared local fake-provider server.
"""
import base64
import contextlib
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from apps.generation.prompting.vision_templates import T as VISION_TEMPLATES

IDENTITY_DETECTION = VISION_TEMPLATES['identityDetection']
FAKE_MEDIA = 'https://fake-media.invalid/'
MAGNIFIC_CDN = 'https://cdn-magnific.freepik.com/'
MAGNIFIC_IMAGE_CDN = 'https://ai-statics.magnific.com/'
# Kling's image API reference gives its result URLs as h1.inkwai.com/bs2/... (deploy.legacy_config.KLING_MEDIA_HOSTS).
KLING_CDN = 'https://h1.inkwai.com/'
KLING_MODELS = {'kling-v3': 8, 'kling-v2-1': 4}     # model_name -> list-price units per text-to-image result
ASSET_HOST = 'ark.ap-southeast-1.byteplusapi.com'
OMNIHUMAN_HOST = 'cv.byteplusapi.com'
PRIVACY_CODE = 'InputImageSensitiveContentDetected.PrivacyInformation'
PRIVACY_MESSAGE = 'The request failed because the input image may contain real person.'
TRANSCRIPT = '[00:00.000 - 00:01.000] Narrator: simulated transcription from the fake provider.'
AGENT_REPLY = 'Simulated agent reply: tell me more about the scene you want to make.'
# The board sticky notes every simulated board text job returns (apps/agents/board.py shape).
BOARD_NOTES = [{'text': 'Simulated idea: open on the empty stage', 'color': 'yellow', 'fill': ''},
               {'text': 'Simulated idea: the lights fail mid-scene', 'color': 'blue', 'fill': ''},
               {'text': 'Simulated idea: end on a single spotlight', 'color': 'pink', 'fill': ''}]
REQUEST_ID = '021760850000000fixture0001'     # BytePlus-style request id (fixture; never a real one)


# ---- each provider's real error shape (as their APIs answer; the values are fixtures) -------------------------
def byteplus_error(code, message, *, param=None, request_id=REQUEST_ID):
    """ModelArk (Seedance/Seedream) error body: the request id rides at the end of the message."""
    error = {'code': code, 'message': f'{message} Request id: {request_id}', 'type': 'BadRequest'}
    if param:
        error['param'] = param
    return {'error': error}


GOOGLE_STATUS = {400: 'INVALID_ARGUMENT', 403: 'PERMISSION_DENIED', 404: 'NOT_FOUND', 408: 'DEADLINE_EXCEEDED', 429: 'RESOURCE_EXHAUSTED',
                 500: 'INTERNAL', 503: 'UNAVAILABLE', 504: 'DEADLINE_EXCEEDED'}


def google_error(status, message='Request failed.', reason=None):
    """Gemini / Interactions API error body (google.rpc.Status), optionally with an ErrorInfo reason."""
    error = {'code': status, 'message': message, 'status': GOOGLE_STATUS.get(status, 'UNKNOWN')}
    if reason:
        error['details'] = [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo', 'reason': reason, 'domain': 'googleapis.com'}]
    return {'error': error}


def kling_error(code, message, request_id='req-sim'):
    return {'code': code, 'message': message, 'request_id': request_id}


def magnific_error(message, invalid_params=None):
    return {'message': message, **({'invalid_params': invalid_params} if invalid_params else {})}


def asset_error(action, code, message, request_id='req-asset-fixture'):
    """BytePlus OpenAPI (asset library) error body."""
    return {'ResponseMetadata': {'RequestId': request_id, 'Action': action, 'Version': '2024-01-01',
                                 'Error': {'Code': code, 'Message': message}}}


def jsonrpc_error(identifier, code, message):
    return {'jsonrpc': '2.0', 'id': identifier, 'error': {'code': code, 'message': message}}


# A representative refusal per provider: (HTTP status, body), for faults and tests.
PROVIDER_ERRORS = {
    'seedance': (400, byteplus_error('InputAudioSensitiveContentDetected',
                                     'The request failed because the input audio may contain sensitive information.', param='content[10]')),
    'seedream': (400, byteplus_error('OutputImageSensitiveContentDetected', 'The request failed because the output image may contain sensitive information.')),
    'gemini': (400, google_error(400, 'API key not valid. Please pass a valid API key.', 'API_KEY_INVALID')),
    'omni': (429, google_error(429, 'Resource has been exhausted (e.g. check quota).')),
    'kling': (429, kling_error(1102, 'Account balance not enough')),
    'magnific': (400, magnific_error('Invalid request', [{'field': 'image', 'reason': 'Image exceeds the maximum size'}])),
    'byteplus-assets': (400, asset_error('CreateAsset', 'InvalidParameter.ImageInvalid', 'The image cannot be used as an asset.')),
}


def png_bytes(size=(64, 48)):
    from PIL import Image
    out = io.BytesIO()
    Image.new('RGB', size, (180, 120, 60)).save(out, format='PNG')
    return out.getvalue()


def mov_bytes():
    """A real one-second QuickTime file (needs ffmpeg, present in the backend image)."""
    if not shutil.which('ffmpeg'):
        return b'\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  ' + b'\x00' * 64
    with tempfile.TemporaryDirectory() as directory:
        target = f'{directory}/v.mov'
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=size=160x90:rate=12', '-t', '1',
                        '-c:v', 'mpeg4', '-f', 'mov', target], check=True)
        with open(target, 'rb') as handle:
            return handle.read()


def mp4_bytes(size='160x90'):
    """A real one-second H.264 + AAC MP4, the shape Magnific returned in a live task; needs ffmpeg."""
    with tempfile.TemporaryDirectory() as directory:
        target = f'{directory}/v.mp4'
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', f'testsrc=size={size}:rate=24',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '1', '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-movflags', '+faststart', '-shortest', '-f', 'mp4', target], check=True)
        with open(target, 'rb') as handle:
            return handle.read()


def board_reply(name, body):
    """A deterministic, valid answer for each board text format, built from the request's own selection."""
    last = body['contents'][-1]['parts'][0]['text']
    selected = []
    if '\n\nSelected board content (JSON):\n' in body['contents'][0]['parts'][0]['text']:
        selected = json.loads(body['contents'][0]['parts'][0]['text'].split('Selected board content (JSON):\n', 1)[1])
    if name == 'rewrite':
        return {'items': [{'id': item['id'], 'text': 'EDITED ' + item['text']} for item in selected]}
    if name == 'recolor':
        return {'items': [{'id': item['id'], **recolor_choice(body, last)} for item in selected]}
    if name == 'cluster':
        half = (len(selected) + 1) // 2
        return {'groups': [{'title': 'First half', 'ids': [item['id'] for item in selected[:half]]},
                           {'title': 'Second half', 'ids': [item['id'] for item in selected[half:]]}]}
    if name == 'summary':
        return {'title': 'Summary', 'body': 'Summary of ' + '; '.join(item['text'] for item in selected)}
    if name == 'layout':
        return {'title': 'Workshop', 'frames': [{'title': 'Warm up', 'notes': [{'text': 'Icebreaker', 'color': 'yellow'}]},
                                                {'title': 'Ideas', 'notes': [{'text': 'Idea one', 'color': 'blue'}, {'text': 'Idea two', 'color': 'green'}]}]}
    if name == 'diagram':
        extra = [{'id': 'd', 'label': 'Review', 'shape': 'rect', 'color': ''}] if len(body['contents']) > 1 else []
        return {'kind': 'flowchart', 'nodes': [{'id': 'a', 'label': 'Start', 'shape': 'ellipse', 'color': ''},
                                               {'id': 'b', 'label': 'Decide', 'shape': 'diamond', 'color': '#6f9bd1'},
                                               {'id': 'c', 'label': 'Finish', 'shape': 'rect', 'color': ''}] + extra,
                'edges': [{'from': 'a', 'to': 'b', 'label': ''}, {'from': 'b', 'to': 'c', 'label': 'yes'}]}
    return {'notes': sticky_reply(body, last)}


# What a model asked for a colour does: the colour the request names, if the response schema lets it say so.
COLOR_HEX = {'black': '#1a1a1a', 'white': '#fafafa', 'grey': '#9ca3af', 'gray': '#9ca3af', 'red': '#c97a72', 'teal': '#5fb3a8',
             'yellow': '#e3c56a', 'orange': '#d99a5b', 'pink': '#d189a7', 'purple': '#9b86c9', 'blue': '#6f9bd1', 'green': '#7fae86',
             'brown': '#8b5a2b', 'cyan': '#00bcd4'}
REQUEST_HEX = re.compile(r'#[0-9a-fA-F]{6}')


def recolor_choice(body, last):
    """The colour a recolour request names, as the schema lets a model say it (a name from the enum, else a hex fill)."""
    properties = body['generationConfig']['responseSchema']['properties']['items']['items']['properties']
    named = next((name for name in COLOR_HEX if re.search(rf'\b{name}\b', last, re.I)), None)
    hexed = REQUEST_HEX.search(last)
    if hexed:
        return {'color': 'yellow', 'fill': hexed[0].lower()}
    if named in (properties['color'].get('enum') or []):
        return {'color': named, 'fill': ''}
    return {'color': 'purple', 'fill': ''}


def sticky_reply(body, last):
    """Sticky notes for a sticky-notes request. The notes carry the colour the prompt names when the response schema can
    express it (an enum member, else a hex in a ``fill`` field); a schema that cannot gets the colour the board showed
    for black before its schema listed it, purple."""
    properties = body['generationConfig']['responseSchema']['properties']['notes']['items']['properties']
    allowed, has_fill = properties['color'].get('enum') or [], 'fill' in properties
    named = next((name for name in COLOR_HEX if re.search(rf'\b{name}\b', last, re.I)), None)
    hexed = REQUEST_HEX.search(last)
    result = []
    for note in BOARD_NOTES:
        entry = dict(note)
        if not has_fill:
            del entry['fill']
        if hexed and has_fill:
            entry['fill'] = hexed[0].lower()
        elif named:
            if named in allowed:
                entry['color'] = named
            elif has_fill:
                entry['fill'] = COLOR_HEX[named]
            else:
                entry['color'] = 'purple'
        result.append(entry)
    return result


class MediaFault(Exception):
    """An injected failure of a media download (the server answers with this HTTP status)."""
    def __init__(self, status):
        super().__init__(f'injected media failure {status}')
        self.status = status


class FakeProviders:
    """Stateful fake of every provider Veevee calls. Thread-safe."""

    def __init__(self, *, seedance_status='succeeded', asset_capacity=None, asset_activation_polls=1):
        self.calls, self.lock, self.task_counter = [], threading.RLock(), 0
        self.seedance_status = seedance_status
        self.seedance_payloads = []
        self.person_reference = None    # what the face-detection vision call reports for any image; None answers nothing usable
        self.gemini_payloads = []       # (model code, body) for each generateContent call
        self.board_payloads = []        # bodies of board sticky-notes text jobs
        self.web_searches = 1           # Google Search queries a board web format's answer reports (groundingMetadata)
        self.omni_payloads, self.omni_polls = [], {}    # Interactions create bodies; interaction id -> GETs so far
        self.omni_running_polls = 1     # GETs answered in_progress before an interaction completes
        self.asset_capacity = asset_capacity          # None = unlimited; int = BytePlus shared pool size
        self.asset_throttle = 0                       # the next N CreateAsset calls hit BytePlus's write limit
        self.asset_throttle_error = (400, 'QuotaWriteQPMExceeded', 'write requests per minute exceeded')   # as seen in production
        self.asset_action_throttle = {}               # action -> the next N calls of it (GetAsset, DeleteAsset, ListAssets...) hit the limit
        self.asset_activation_polls = asset_activation_polls
        self.reject_image_sha256 = set()    # inline (data URL) images with these SHA-256s are refused as a real person
        self.reject_mode = 'create'         # 'create': 400 at task creation; 'async': accept the task, fail it when polled
        self.rejected_tasks = set()
        self.groups, self.assets = {}, {}
        self.png, self.mov = png_bytes(), mov_bytes()
        self.mp4 = mp4_bytes() if shutil.which('ffmpeg') else b''
        self.magnific_tasks = {}
        self.kling_payloads, self.kling_tasks = [], {}  # create bodies; task id -> {'body', 'polls'}
        self.kling_running_polls = 1    # GETs answered 'processing' before a Kling task succeeds
        self.omnihuman_payloads, self.omnihuman_polls = [], {}     # submit bodies; task id -> result queries so far
        self.faults = []        # [{'match': regex on 'METHOD host/path' or 'FETCH url', 'status', 'payload', 'count'}]: the next N matching calls fail
        # Accepted tasks that the provider then fails (each provider's own failed-task shape): None = tasks succeed.
        self.seedance_task_error = None     # {'code', 'message'}: every polled Seedance task fails with it
        self.omni_task_error = None         # {'code', 'message'}: the interaction ends status 'failed' with it
        self.kling_task_error = None        # task_status_msg: the task ends task_status 'failed'
        self.magnific_task_error = None     # data.error: the task ends status 'FAILED'
        self._stack = contextlib.ExitStack()

    # ---- plain handler -------------------------------------------------
    def fault(self, line):
        """The injected failure for this call, if a configured fault matches it (each fault answers `count` calls)."""
        with self.lock:
            for fault in self.faults:
                if fault.get('count', 1) > 0 and re.search(fault['match'], line):
                    fault['count'] = fault.get('count', 1) - 1
                    return fault.get('status', 429), fault.get('payload') or {'error': {'code': 'TooManyRequests', 'message': 'injected limit'}}
        return None

    def image_requests(self):
        """Each Gemini image generation seen so far: its model, image config, prompt texts and inline image digests (no bytes)."""
        with self.lock:
            payloads = list(self.gemini_payloads)
        result = []
        for model, data in payloads:
            config = data.get('generationConfig') if isinstance(data, dict) else None
            if not isinstance(config, dict) or 'imageConfig' not in config:
                continue
            parts = [part for item in data.get('contents') or [] for part in item.get('parts') or []]
            images = [part['inlineData'] for part in parts if 'inlineData' in part]
            result.append({'model': model, 'imageConfig': config['imageConfig'], 'images': len(images),
                           # Digests of the decoded inline bytes, so specs can tell which image (e.g. a previous output) was sent.
                           'imageSha256': [hashlib.sha256(base64.b64decode(image.get('data') or '')).hexdigest() for image in images],
                           'texts': [part['text'] for part in parts if 'text' in part]})
        return result

    def handle(self, method, url, body=None):
        """Return (status, payload) where payload is a dict (JSON) for provider APIs."""
        parts = urlsplit(url)
        host, path = parts.hostname or '', parts.path or '/'
        with self.lock:
            self.calls.append((method, host + path + ('?' + parts.query if host == ASSET_HOST else '')))
        injected = self.fault(f'{method} {host}{path}')
        if injected:
            return injected
        data = body if isinstance(body, dict) else (json.loads(body) if body else {})
        gemini = re.fullmatch(r'/v1beta/models/([a-z0-9.-]+):generateContent', path)
        if host == 'generativelanguage.googleapis.com' and gemini and method == 'POST':
            with self.lock:
                self.gemini_payloads.append((gemini[1], data))
            from apps.agents.board import body_format
            board = body_format(data)
            if board:     # a board AI text job: Create with AI (any format), a Sidekick, Flow step, Catch up or AI search
                from apps.agents.sidekick import MOCK_OUTPUTS
                with self.lock:
                    self.board_payloads.append(data)
                reply = MOCK_OUTPUTS[board] if board in MOCK_OUTPUTS else board_reply(board, data)
                candidate = {'content': {'role': 'model', 'parts': [{'text': json.dumps(reply)}]}, 'finishReason': 'STOP'}
                if data.get('tools') and self.web_searches:
                    candidate['groundingMetadata'] = {'webSearchQueries': [f'mock query {n}' for n in range(self.web_searches)]}
                return 200, {'candidates': [candidate], 'usageMetadata': {'promptTokenCount': 300, 'candidatesTokenCount': 90}}
            if 'systemInstruction' in data:     # the admin chat agent (apps/agents)
                return 200, {'candidates': [{'content': {'role': 'model', 'parts': [{'text': AGENT_REPLY}]}, 'finishReason': 'STOP'}],
                             'usageMetadata': {'promptTokenCount': 40, 'candidatesTokenCount': 12}}
            contents = data.get('contents') if isinstance(data.get('contents'), list) else []
            parts = [part for item in contents if isinstance(item, dict) for part in item.get('parts') or [] if isinstance(part, dict)]
            if self.person_reference is not None and any(part.get('text') == IDENTITY_DETECTION for part in parts):
                return 200, {'candidates': [{'content': {'role': 'model', 'parts': [{'text': json.dumps({'person_reference': self.person_reference})}]},
                                             'finishReason': 'STOP'}], 'usageMetadata': {'promptTokenCount': 120, 'candidatesTokenCount': 6}}
            if any(str((part.get('inlineData') or {}).get('mimeType', '')).startswith('audio/') for part in parts):
                return 200, {'candidates': [{'content': {'role': 'model', 'parts': [{'text': TRANSCRIPT}]}, 'finishReason': 'STOP'}],
                             'usageMetadata': {'promptTokenCount': 120, 'candidatesTokenCount': 20}}
            return 200, {'candidates': [{'content': {'parts': [{'inlineData': {'mimeType': 'image/png', 'data': base64.b64encode(self.png).decode()}}]},
                                         'finishReason': 'STOP'}], 'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 1290}}
        model = re.fullmatch(r'/v1beta/models/([a-z0-9.-]+)', path)
        if host == 'generativelanguage.googleapis.com' and model and method == 'GET':     # models.get (admin status probe)
            return 200, {'name': 'models/' + model[1], 'supportedGenerationMethods': ['generateContent']}
        # Gemini Omni Flash (Interactions API, background): create returns an id; GET returns the documented REST shape,
        # the video inline in steps[].content[] (ai.google.dev/gemini-api/docs/omni, read 2026-10-18).
        vertex_omni = re.fullmatch(r'/v1beta1/projects/[a-z0-9-]+/locations/global/interactions', path)
        if host == 'aiplatform.googleapis.com' and vertex_omni and method == 'POST':
            with self.lock:
                self.task_counter += 1
                interaction = f'v1_omni-sim-{self.task_counter}'
                self.omni_payloads.append(data)
                self.omni_polls[interaction] = 0
            return 200, {'id': interaction, 'status': 'in_progress', 'model': data.get('model'), 'object': 'interaction'}
        omni = re.fullmatch(r'/v1beta1/projects/[a-z0-9-]+/locations/global/interactions/(v1_omni-sim-\d+)', path)
        if host == 'aiplatform.googleapis.com' and omni and method == 'GET' and omni[1] in self.omni_polls:
            with self.lock:
                self.omni_polls[omni[1]] += 1
                done = self.omni_polls[omni[1]] > self.omni_running_polls
            if not done:
                return 200, {'id': omni[1], 'status': 'in_progress', 'object': 'interaction'}
            if self.omni_task_error:
                return 200, {'id': omni[1], 'status': 'failed', 'object': 'interaction', 'error': dict(self.omni_task_error)}
            video, mime = (self.mp4, 'video/mp4') if self.mp4 else (self.mov, 'video/quicktime')
            return 200, {'id': omni[1], 'status': 'completed', 'object': 'interaction', 'steps': [
                {'type': 'user_input', 'content': [{'type': 'text', 'text': 'prompt'}]},
                {'type': 'model_output', 'content': [{'type': 'video', 'mime_type': mime, 'data': base64.b64encode(video).decode()}]}]}
        if host.endswith('bytepluses.com') and path.endswith('/images/generations') and method == 'POST':
            return 200, {'data': [{'url': FAKE_MEDIA + 'seedream.png'}], 'usage': {'generated_images': 1}}
        if host.endswith('bytepluses.com') and path.endswith('/contents/generations/tasks') and method == 'POST':
            missing = [part['image_url']['url'] for part in (data.get('content') or [])
                       if part.get('type') == 'image_url' and str(part['image_url'].get('url', '')).startswith('asset://')
                       and self.assets.get(part['image_url']['url'][len('asset://'):], {}).get('Status') != 'Active']
            if missing:     # real BytePlus rejects unknown/inactive assets before accepting the task
                return 400, {'error': {'code': 'InvalidParameter', 'message': f'asset not found or not active: {missing[0]}'}}
            refused = self.refused_inline(data)
            if refused and self.reject_mode != 'async':
                return 400, {'error': {'code': PRIVACY_CODE, 'message': PRIVACY_MESSAGE}}
            with self.lock:
                self.task_counter += 1
                self.seedance_payloads.append(data)
                if refused:
                    self.rejected_tasks.add(f'cgt-sim-{self.task_counter}')
                return 200, {'id': f'cgt-sim-{self.task_counter}'}
        task = re.search(r'/contents/generations/tasks/(cgt-sim-\d+)$', path)
        if host.endswith('bytepluses.com') and task and method == 'GET':
            status = 'failed' if task[1] in self.rejected_tasks or self.seedance_task_error else self.seedance_status
            payload = {'id': task[1], 'status': status, 'created_at': 1, 'updated_at': 2,
                       'usage': {'completion_tokens': 100000, 'total_tokens': 100000}}
            if task[1] in self.rejected_tasks:
                payload['error'] = {'code': PRIVACY_CODE, 'message': PRIVACY_MESSAGE}
            elif self.seedance_task_error:
                payload['error'] = dict(self.seedance_task_error)
            elif self.seedance_status == 'succeeded':
                payload['content'] = {'video_url': FAKE_MEDIA + 'video.mov'}
            return 200, payload
        if host == 'api.magnific.com' and method == 'POST' and path.startswith('/v1/ai/'):
            with self.lock:
                self.task_counter += 1
                task = f'mag-sim-{self.task_counter}'
                self.magnific_tasks[task] = {'path': path, 'body': data}
            return 200, {'data': {'task_id': task, 'status': 'CREATED', 'generated': []}}
        status = re.fullmatch(r'(/v1/ai/[a-z0-9-]+)/(mag-sim-\d+)', path)
        if host == 'api.magnific.com' and method == 'GET' and status and status[2] in self.magnific_tasks:
            created = self.magnific_tasks[status[2]]
            # Documented get-task paths: the create path, except Turbo which is read via the standard endpoint.
            expected = '/v1/ai/video-upscaler' if created['path'] == '/v1/ai/video-upscaler/turbo' else created['path']
            if status[1] != expected:
                raise AssertionError(f'Magnific task {status[2]} polled on {status[1]}, expected {expected}')
            if created['path'].startswith('/v1/ai/video-upscaler'):
                generated = [MAGNIFIC_CDN + status[2] + '.mp4?token=t']
                if (created['body'] or {}).get('output_format') == 'prores_422_hq':
                    generated = [MAGNIFIC_CDN + status[2] + '-preview.mp4?token=t', MAGNIFIC_CDN + status[2] + '.mov?token=t']
            else:
                generated = [MAGNIFIC_IMAGE_CDN + status[2] + '.png?token=t']
            if self.magnific_task_error:
                return 200, {'data': {'task_id': status[2], 'status': 'FAILED', 'error': self.magnific_task_error, 'generated': []}}
            return 200, {'data': {'task_id': status[2], 'status': 'COMPLETED', 'generated': generated}}
        # Kling image tasks (kling.ai/document-api/api/image/3-0-omni/image-generation, read 2026-10-19): create returns
        # a task id; GET returns task_status submitted/processing/succeed/failed and task_result.images[].url.
        if host.endswith('.klingai.com') and path == '/v1/images/generations' and method == 'POST':
            if data.get('model_name') not in KLING_MODELS or data.get('n') != 1:
                return 400, {'code': 1201, 'message': 'Invalid request parameters', 'request_id': 'req-sim'}
            with self.lock:
                self.task_counter += 1
                task = f'kling-sim-{self.task_counter}'
                self.kling_payloads.append(data)
                self.kling_tasks[task] = {'body': data, 'polls': 0}
            return 200, {'code': 0, 'message': 'SUCCEED', 'request_id': 'req-sim',
                         'data': {'task_id': task, 'task_status': 'submitted', 'created_at': 1, 'updated_at': 1}}
        kling = re.fullmatch(r'/v1/images/generations/(kling-sim-\d+)', path)
        if host.endswith('.klingai.com') and kling and method == 'GET' and kling[1] in self.kling_tasks:
            with self.lock:
                created = self.kling_tasks[kling[1]]
                created['polls'] += 1
                done = created['polls'] > self.kling_running_polls
            task = {'task_id': kling[1], 'task_status': 'succeed' if done else 'processing', 'created_at': 1, 'updated_at': 2}
            if done and self.kling_task_error:
                task.update(task_status='failed', task_status_msg=self.kling_task_error)
                return 200, {'code': 0, 'message': 'SUCCEED', 'request_id': 'req-sim', 'data': task}
            if done:
                body = created['body']
                units = KLING_MODELS[body['model_name']] * (2 if body.get('image') and body['model_name'] == 'kling-v2-1' else 1)
                task.update(final_unit_deduction=str(units),
                            task_result={'images': [{'index': 0, 'url': KLING_CDN + 'bs2/upload-kling-api/sim/' + kling[1] + '.png'}]})
            return 200, {'code': 0, 'message': 'SUCCEED', 'request_id': 'req-sim', 'data': task}
        if host == ASSET_HOST and method == 'POST' and path == '/':
            action = (parse_qs(parts.query).get('Action') or [''])[0]
            return self.asset_api(action, data)
        if host == OMNIHUMAN_HOST and method == 'POST' and path == '/':
            return self.omnihuman_api((parse_qs(parts.query).get('Action') or [''])[0], data)
        raise AssertionError(f'Unexpected provider request {method} {host}{path}')

    def refused_inline(self, data):
        """True when an inline (data URL) image of this Seedance request is one the fake has been told to refuse as a face."""
        for part in data.get('content') or []:
            url = str((part.get('image_url') or {}).get('url', '')) if part.get('type') == 'image_url' else ''
            if url.startswith('data:') and ',' in url:
                try:
                    if hashlib.sha256(base64.b64decode(url.split(',', 1)[1])).hexdigest() in self.reject_image_sha256:
                        return True
                except ValueError:
                    continue
        return False

    @staticmethod
    def page(rows, body):
        """One page of a BytePlus listing: MaxResults rows from the NextToken offset."""
        start, size = int(body.get('NextToken') or 0), int(body.get('MaxResults') or 50)
        more = start + size < len(rows)
        return {'Items': rows[start:start + size], 'NextToken': str(start + size) if more else ''}

    def asset_api(self, action, body):
        meta = {'RequestId': 'req-' + uuid.uuid4().hex[:12], 'Action': action, 'Version': '2024-01-01'}

        def ok(result):
            return 200, {'ResponseMetadata': meta, 'Result': result}

        def error(status, code, message):
            return status, {'ResponseMetadata': {**meta, 'Error': {'Code': code, 'Message': message}}}
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        with self.lock:
            identifier = body.get('Id')
            if self.asset_action_throttle.get(action, 0) > 0:
                self.asset_action_throttle[action] -= 1
                return error(*self.asset_throttle_error)
            if action == 'CreateAssetGroup':
                gid = 'group-' + uuid.uuid4().hex[:16]
                self.groups[gid] = {'Id': gid, 'Name': body.get('Name', ''), 'GroupType': body.get('GroupType', 'AIGC'),
                                    'ProjectName': body.get('ProjectName', 'default'), 'CreateTime': now}
                return ok({'Id': gid})
            if action == 'GetAssetGroup':
                return ok(self.groups[identifier]) if identifier in self.groups else error(404, 'NotFound.group_id', 'group not found')
            if action == 'DeleteAssetGroup':
                if identifier not in self.groups:
                    return error(404, 'NotFound.group_id', 'group not found')
                if any(a['GroupId'] == identifier and a['Status'] != 'Deleted' for a in self.assets.values()):
                    return error(409, 'Conflict.group_not_empty', 'delete the assets in the group first')
                del self.groups[identifier]
                return ok({})
            if action == 'ListAssetGroups':
                flt = body.get('Filter') or {}
                rows = [g for g in self.groups.values() if flt.get('Name', '') in g['Name']]
                if flt.get('GroupIds'):
                    rows = [g for g in rows if g['Id'] in flt['GroupIds']]
                return ok(self.page(rows, body))
            if action == 'CreateAsset':
                if self.asset_throttle > 0:
                    self.asset_throttle -= 1
                    return error(*self.asset_throttle_error)
                if body.get('GroupId') not in self.groups:
                    return error(404, 'NotFound.group_id', 'group not found')
                live = [a for a in self.assets.values() if a['Status'] != 'Deleted']
                if self.asset_capacity is not None and len(live) >= self.asset_capacity:
                    return error(400, 'QuotaSharedPoolExceeded', 'The shared asset pool is full.')
                aid = 'asset-' + uuid.uuid4().hex[:16]
                self.assets[aid] = {'Id': aid, 'GroupId': body['GroupId'], 'Name': body.get('Name', ''), 'URL': body.get('URL'),
                                    'AssetType': body.get('AssetType', 'Image'), 'ProjectName': body.get('ProjectName', 'default'),
                                    'Status': 'Processing' if self.asset_activation_polls else 'Active', 'CreateTime': now, '_polls': 0}
                return ok({'Id': aid, 'Status': self.assets[aid]['Status']})
            if action == 'GetAsset':
                asset = self.assets.get(identifier)
                if not asset or asset['Status'] == 'Deleted':
                    return error(404, 'NotFound.asset_id', 'asset not found')
                asset['_polls'] += 1
                if asset['Status'] == 'Processing' and asset['_polls'] >= self.asset_activation_polls:
                    asset['Status'] = 'Active'
                return ok({k: v for k, v in asset.items() if not k.startswith('_')})
            if action == 'ListAssets':
                flt = body.get('Filter') or {}
                rows = [a for a in self.assets.values() if a['Status'] != 'Deleted']
                if flt.get('GroupIds'):
                    rows = [a for a in rows if a['GroupId'] in flt['GroupIds']]
                if flt.get('Statuses'):
                    rows = [a for a in rows if a['Status'] in flt['Statuses']]
                return ok(self.page([{k: v for k, v in a.items() if not k.startswith('_')} for a in rows], body))
            if action == 'DeleteAsset':
                asset = self.assets.get(identifier)
                if not asset or asset['Status'] == 'Deleted':
                    return error(404, 'NotFound.asset_id', 'asset not found')
                asset['Status'] = 'Deleted'
                return ok({})
        return error(400, 'InvalidAction', f'Fake does not implement {action}')

    def omnihuman_api(self, action, body):
        """BytePlus Vision OmniHuman 2.0 (CVSync2Async*): one 'generating' result query, then done with an MP4 URL."""
        if action == 'CVSync2AsyncSubmitTask':
            if len(body.get('image_urls') or []) != 1 or not body.get('audio_url'):
                return 400, {'code': 50200, 'message': 'Invalid request parameters', 'data': None}
            with self.lock:
                self.task_counter += 1
                task = f'omnihuman-sim-{self.task_counter}'
                self.omnihuman_payloads.append(body)
                self.omnihuman_polls[task] = 0
            return 200, {'code': 10000, 'message': 'Success', 'data': {'task_id': task}}
        if action in ('CVSync2AsyncGetResult', 'CVCancelTask') and body.get('task_id') in self.omnihuman_polls:
            if action == 'CVCancelTask':
                return 200, {'code': 10000, 'message': 'Success'}
            with self.lock:
                self.omnihuman_polls[body['task_id']] += 1
                done = self.omnihuman_polls[body['task_id']] > 1
            data = {'status': 'done', 'video_url': FAKE_MEDIA + 'omnihuman/' + body['task_id'] + '.mp4'} if done else {'status': 'generating'}
            return 200, {'code': 10000, 'message': 'Success', 'data': data}
        return 200, {'code': 50215, 'message': 'Task not found', 'data': None}

    def live_asset_count(self):
        with self.lock:
            return sum(1 for a in self.assets.values() if a['Status'] != 'Deleted')

    def media(self, url):
        with self.lock:
            self.calls.append(('FETCH', url))
        injected = self.fault(f'FETCH {url}')
        if injected:
            raise MediaFault(injected[0])
        if url == FAKE_MEDIA + 'seedream.png':
            return self.png, 'image/png'
        if url == FAKE_MEDIA + 'video.mov':
            return self.mov, 'video/quicktime'
        if url.startswith(FAKE_MEDIA + 'omnihuman/omnihuman-sim-') and url.endswith('.mp4'):
            return self.mp4, 'video/mp4'
        if url.startswith(KLING_CDN + 'bs2/upload-kling-api/sim/kling-sim-') and url.endswith('.png'):
            return self.png, 'image/png'
        if url.startswith((MAGNIFIC_CDN, MAGNIFIC_IMAGE_CDN)):
            path = url.split('?')[0]
            if path.endswith('.png'):
                return self.png, 'image/png'
            if path.endswith('.mov'):
                return self.mov, 'video/quicktime'
            if path.endswith('.mp4'):
                return self.mp4, 'video/mp4'
        raise AssertionError(f'Unexpected media fetch {url}')

    # ---- in-process patching (tests) ------------------------------------
    def request(self, transport, method, url, *, headers=None, body=None, raw_body=None, signal=None):
        from apps.integrations.transport import HttpResult
        if signal is not None:
            signal.check()
        status, payload = self.handle(method, url, body if body is not None else raw_body)
        return HttpResult(status=status, body=json.dumps(payload).encode(), headers={'content-type': 'application/json'})

    fetch = media

    def __enter__(self):
        fake = self

        def request(transport_self, method, url, **kwargs):
            return fake.request(transport_self, method, url, **kwargs)
        self._stack.enter_context(patch('apps.integrations.transport.HttpTransport._send', request))
        for target in ('apps.integrations.remote.get_media_fetcher', 'apps.media.persistence.get_media_fetcher',
                       'apps.generation.services.poller.get_media_fetcher', 'apps.generation.services.image_execution.get_media_fetcher'):
            self._stack.enter_context(patch(target, lambda **kwargs: fake.fetch))
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)
