"""Board "Create with AI" jobs: allowlist, quotes, idempotent submission, worker execution, admission and paid guard.

Provider calls reach only ``testsupport.fake_providers`` (``HttpTransport._send`` replaced); nothing leaves the machine.
"""
import contextlib
import json
import os
import threading
import time
import uuid
from unittest.mock import patch

from django.db import connection
from django.test import Client, SimpleTestCase, TransactionTestCase, override_settings

from apps.admin_dashboard import tests as session_fixtures
from apps.agents import board as board_formats
from apps.agents.llm import BoardTextTransport, advanced_agent_model, agent_endpoint, agent_model, board_payload_allowed
from apps.generation.models import Generation
from apps.generation.services import admission, paid_guard, reads
from apps.generation.services.deadline import Cancellation
from apps.generation.services.executor import process_generation
from apps.generation.test_paid_guard_audio_agent import LIMITED, UNLIMITED, LedgerCursor
from apps.integrations.transport import HttpTransport, ProviderError
from apps.library.models import OrganizationIdempotencyKey
from apps.media.storage import MemoryAdapter, StorageService
from apps.projects.models import Project
from deploy import gateway
from testsupport.fake_providers import BOARD_NOTES, FakeProviders
from .models import BoardAiJob, CanvasBoard

MODEL = 'gemini-flash-latest'
ADVANCED_MODEL = 'gemini-pro-latest'
ENDPOINT = agent_endpoint(MODEL)
WORKER_ENV = {'GOOGLE_API_KEY': 'fixture-google-key'}
GEMINI_PATH = r'POST generativelanguage\.googleapis\.com/v1beta/models/gemini-flash-latest:generateContent'


def now():
    return int(time.time() * 1000)


def stickies_body(prompt='five ideas for a teaser'):
    return board_formats.build_body(board_formats.submission_input('stickies', MODEL, board_formats.conversation(prompt)))


def text_contract(**changes):
    value = board_formats.submission_input('stickies', MODEL, board_formats.conversation('ideas'))
    contract = {name: None for name in ('id', 'user_id', 'kind', 'model', 'duration', 'resolution', 'generate_audio', 'draft_mode',
                'draft_task_id', 'bitrate_mode', 'video_task_mode', 'aspect_ratio', 'prompt', 'submission_input', 'reference_images',
                'reference_videos', 'reference_audios', 'continuation_frame_url', 'last_frame_url', 'project_id', 'folder_id',
                'track_characters', 'width', 'height')}
    contract.update(id=str(uuid.uuid4()), user_id=str(uuid.uuid4()), kind='text', model=f'Gemini ({MODEL})', prompt='ideas',
                    aspect_ratio='', submission_input=value)
    contract.update(changes)
    return contract


class BoardPayloadAllowlistTests(SimpleTestCase):
    """Board prompts go through the agents payload allowlist: one format's exact prompt, schema and config, text turns."""

    def test_black_and_other_requested_colors_survive_parsing(self):
        item = board_formats.STICKIES_SCHEMA['properties']['notes']['items']
        self.assertEqual((item['properties']['color']['enum'], 'fill' in item['required']), (list(board_formats.STICKY_COLORS), True))
        for name in ('black', 'white', 'grey', 'red', 'teal'):
            self.assertIn(name, board_formats.STICKY_COLORS)
        parsed = board_formats.parse_output('stickies', json.dumps({'notes': [
            {'text': 'a', 'color': 'black', 'fill': ''}, {'text': 'b', 'color': 'yellow', 'fill': '#FF00AA'},
            {'text': 'c', 'color': 'teal', 'fill': 'magenta'}, {'text': 'd', 'color': 'blue', 'fill': 7}]}))
        self.assertEqual([(note['color'], note['fill']) for note in parsed['notes']],
                         [('black', ''), ('yellow', '#ff00aa'), ('teal', ''), ('blue', '')])
        self.assertEqual(board_formats.sticky_list([{'text': 'x', 'color': 'black', 'fill': '#123456'}]),
                         [{'text': 'x', 'color': 'black', 'fill': '#123456'}])

    def test_only_the_exact_board_shape_is_allowed(self):
        body = stickies_body()
        self.assertTrue(board_payload_allowed(body))
        refine = board_formats.build_body(board_formats.submission_input('stickies', MODEL, board_formats.conversation(
            'shorter', ('five ideas', {'notes': [{'text': 'a', 'color': 'yellow'}]}))))
        self.assertTrue(board_payload_allowed(refine))

        def changed(edit):
            value = json.loads(json.dumps(body))
            edit(value)
            return value
        variants = {
            'tools': changed(lambda b: b.update(tools=[{'googleSearch': {}}])),
            'other system prompt': changed(lambda b: b['systemInstruction']['parts'][0].update(text='You are a pirate.')),
            'more candidates': changed(lambda b: b['generationConfig'].update(candidateCount=4)),
            'bigger output': changed(lambda b: b['generationConfig'].update(maxOutputTokens=65536)),
            'other schema': changed(lambda b: b['generationConfig'].update(responseSchema={'type': 'STRING'})),
            'no generation config': changed(lambda b: b.pop('generationConfig')),
            'image part': changed(lambda b: b['contents'][0]['parts'].append({'inlineData': {'mimeType': 'image/png', 'data': 'AA=='}})),
            'file part': changed(lambda b: b['contents'][0].update(parts=[{'fileData': {'fileUri': 'x'}}])),
            'model first': changed(lambda b: b['contents'][0].update(role='model')),
            'even turns': changed(lambda b: b['contents'].append({'role': 'model', 'parts': [{'text': 'x'}]})),
            'too many turns': changed(lambda b: b['contents'].extend([{'role': 'model', 'parts': [{'text': 'x'}]},
                                                                      {'role': 'user', 'parts': [{'text': 'y'}]}] * 2)),
            'oversized turn': changed(lambda b: b['contents'][0]['parts'][0].update(text='x' * (board_formats.MAX_TURN_CHARS + 1))),
            'empty turn': changed(lambda b: b['contents'][0]['parts'][0].update(text='  ')),
            'extra top-level key': changed(lambda b: b.update(safetySettings=[])),
        }
        for name, value in variants.items():
            with self.subTest(name):
                self.assertFalse(board_payload_allowed(value))
        self.assertFalse(board_payload_allowed(None))
        self.assertFalse(board_payload_allowed({}))

    def test_the_board_transport_refuses_anything_else_before_the_network(self):
        sent = []
        with patch.object(HttpTransport, '_send', lambda self, method, url, **kwargs: sent.append(url)):
            transport = BoardTextTransport(MODEL)
            for method, url, body in (('POST', ENDPOINT, {**stickies_body(), 'tools': []}),
                                      ('POST', agent_endpoint('gemini-2.5-pro'), stickies_body()),
                                      ('GET', ENDPOINT, None)):
                with self.subTest(url=url, method=method), self.assertRaises(ProviderError) as raised:
                    transport.request(method, url, body=body)
                self.assertEqual((raised.exception.code, raised.exception.may_have_submitted), ('agent_scope', False))
            transport.request('POST', ENDPOINT, body=stickies_body())
            # Advanced processing sends the same allowlisted body to the stronger model's endpoint, and only there.
            advanced = BoardTextTransport(ADVANCED_MODEL)
            with self.assertRaises(ProviderError):
                advanced.request('POST', ENDPOINT, body=stickies_body())
            advanced.request('POST', agent_endpoint(ADVANCED_MODEL), body=stickies_body())
        self.assertEqual(sent, [ENDPOINT, agent_endpoint(ADVANCED_MODEL)])

    def test_on_vertex_board_text_runs_on_served_models_at_the_vertex_host_and_the_guard_follows(self):
        vertex = {'GOOGLE_GENAI_BACKEND': 'vertex', 'GCP_PROJECT_ID': 'veevee-project'}
        # Vertex serves no `-latest` aliases: the defaults are pinned models it lists; explicit choices still win.
        self.assertEqual((agent_model(vertex), advanced_agent_model(vertex)), ('gemini-3.8-flash', 'gemini-3.1-pro-preview'))
        self.assertEqual((agent_model({}), advanced_agent_model({})), (MODEL, ADVANCED_MODEL))
        self.assertEqual(agent_model({**vertex, 'AGENT_LLM_MODEL': 'gemini-2.5-pro'}), 'gemini-2.5-pro')
        endpoint = ('https://aiplatform.googleapis.com/v1/projects/veevee-project/locations/global/publishers/google/models/'
                    'gemini-3.8-flash:generateContent')
        sent = []
        with patch.dict(os.environ, vertex), patch.object(HttpTransport, '_send', lambda self, method, url, **kwargs: sent.append(url)):
            self.assertEqual(agent_endpoint('gemini-3.8-flash'), endpoint)
            transport = BoardTextTransport('gemini-3.8-flash')
            self.assertEqual((transport.endpoint, transport.allowed_hosts), (endpoint, frozenset({'aiplatform.googleapis.com'})))
            value = board_formats.submission_input('stickies', 'gemini-3.8-flash', board_formats.conversation('ideas'))
            transport.request('POST', endpoint, body=board_formats.build_body(value))
            contract = text_contract(model='Gemini (gemini-3.8-flash)', submission_input=value)
            self.assertEqual(paid_guard.quote_for(contract, UNLIMITED)['allowed_paid_endpoints'], [endpoint])
        self.assertEqual(sent, [endpoint])

    def test_the_paid_guard_pins_a_text_job_to_its_model_endpoint_and_exact_request(self):
        contract = text_contract()
        self.assertEqual(paid_guard.quote_for(contract, UNLIMITED),
                         {'maximum_cents': 0, 'pricing_status': 'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE',
                          'allowed_paid_endpoints': [ENDPOINT], 'provider_payload_allowed_values': {}})
        for change, message in (({'model': 'Gemini (gemini-2.5-pro)'}, 'outside its Gemini model'),
                                ({'submission_input': {'version': 1, 'operation': 'audio-transcription'}}, 'New board text job only'),
                                ({'submission_input': None}, 'New board text job only'),
                                ({'user_id': None}, 'New authenticated initial jobs only')):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, message):
                paid_guard.quote_for(text_contract(**change), UNLIMITED)
        with self.assertRaisesRegex(ValueError, 'No verified maximum charge quote'):
            paid_guard.quote_for(contract, LIMITED)
        self.assertTrue(paid_guard.text_payload_matches(board_formats.build_body(contract['submission_input']), contract))
        self.assertFalse(paid_guard.text_payload_matches(stickies_body('another prompt'), contract))
        self.assertFalse(paid_guard.text_payload_matches({**board_formats.build_body(contract['submission_input']), 'tools': []}, contract))
        # An advanced job is pinned to the stronger model it stored, never to the basic one.
        value = board_formats.submission_input('stickies', ADVANCED_MODEL, board_formats.conversation('ideas'))
        advanced = text_contract(model=f'Gemini ({ADVANCED_MODEL})', submission_input=value)
        self.assertEqual(paid_guard.quote_for(advanced, UNLIMITED)['allowed_paid_endpoints'], [agent_endpoint(ADVANCED_MODEL)])
        with self.assertRaisesRegex(ValueError, 'outside its Gemini model'):
            paid_guard.quote_for(text_contract(submission_input=value), UNLIMITED)
        self.assertTrue(paid_guard.text_payload_matches(board_formats.build_body(value), advanced))

    def test_results_are_validated_before_the_board_sees_them(self):
        parsed = board_formats.parse_output('stickies', json.dumps({'notes': [
            {'text': '  first  ', 'color': 'blue'}, {'text': '', 'color': 'blue'}, {'text': 'x' * 400, 'color': 'magenta'}, 'junk']}))
        self.assertEqual(parsed, {'notes': [{'text': 'first', 'color': 'blue', 'fill': ''},
                                            {'text': 'x' * board_formats.MAX_STICKY_CHARS, 'color': 'yellow', 'fill': ''}]})
        many = board_formats.parse_output('stickies', json.dumps({'notes': [{'text': str(n), 'color': 'green'} for n in range(40)]}))
        self.assertEqual(len(many['notes']), board_formats.MAX_STICKIES)
        for text in ('not json', '[]', '{"notes": []}', '{"notes": [{"text": " "}]}', '{"ideas": ["a"]}'):
            with self.subTest(text=text), self.assertRaises(board_formats.UnusableResult):
                board_formats.parse_output('stickies', text)

    def test_the_gateway_opens_board_submissions_only_with_the_paid_initial_routes(self):
        board = uuid.uuid4()
        path = f'/api/canvas-boards/{board}/ai-jobs'
        # The gateway decodes the path once before any allowlist decision (percent-encoded spellings are covered by
        # deploy/test_gateway_routes), and Django resolves an uppercase board id, so every spelling is the paid route.
        for spelling in (path, path + '/', f'/api/canvas-boards/{str(board).upper()}/ai-jobs', f'/api/canvas-boards/{board}/AI-JOBS'):
            with self.subTest(spelling=spelling):
                self.assertFalse(gateway.allowed('POST', spelling))
                self.assertTrue(gateway.allowed('POST', spelling, paid_initial_routes=True))
                self.assertEqual(gateway.upstream_wait('POST', spelling), 120)
        for method, route in (('POST', path + '/quote'), ('GET', path), ('PATCH', path + '/' + str(uuid.uuid4()))):
            with self.subTest(method=method, route=route):
                self.assertTrue(gateway.allowed(method, route))


class BoardFixture(TransactionTestCase):
    def setUp(self):
        session_fixtures.SettingsTests.setUp(self)
        session_fixtures.SettingsTests.cookie(self)
        self.actor_id = uuid.UUID(session_fixtures.UID)
        self.project = Project.objects.create(id=uuid.uuid4(), name='Board project', created_at=1, updated_at=1)
        self.board = CanvasBoard.objects.create(id=uuid.uuid4(), project_id=self.project.id, name='Ideas', data={'version': 1},
                                                created_at=1, updated_at=1)
        self.storage = StorageService(MemoryAdapter())
        self.base = f'/api/canvas-boards/{self.board.id}/ai-jobs'

    def submit(self, body, key='board-key-0001'):
        headers = {'HTTP_IDEMPOTENCY_KEY': key} if key else {}
        with override_settings(VEEVEE_MEDIA_STORAGE=self.storage):
            return self.client.post(self.base, body, content_type='application/json', **headers)

    def quote(self, body):
        with override_settings(VEEVEE_MEDIA_STORAGE=self.storage):
            return self.client.post(self.base + '/quote', body, content_type='application/json')

    def jobs(self, *ids):
        return self.client.get(self.base, {'ids': ','.join(ids)} if ids else {}).json()['jobs']

    def run_worker(self, generation_id):
        return process_generation(generation_id, owner='board-test:' + uuid.uuid4().hex, signal=Cancellation(), env=WORKER_ENV,
                                  heartbeat=False)

    def expected_cost(self, prompt, model=MODEL, rate=250):
        value = board_formats.submission_input('stickies', model, board_formats.conversation(prompt))
        return -(-rate * board_formats.estimated_tokens(value) // 1000000)


class BoardAiJobTests(BoardFixture):
    def test_a_quote_prices_the_job_and_stores_nothing(self):
        response = self.quote({'format': 'stickies', 'prompt': 'ideas for a teaser'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['quote'], {'format': 'stickies', 'processing': 'basic', 'model': f'Gemini ({MODEL})',
                                                    'costCents': self.expected_cost('ideas for a teaser')})
        self.assertGreaterEqual(response.json()['quote']['costCents'], 1)
        image = self.quote({'format': 'image', 'prompt': 'a lantern', 'model': 'Nano Banana 2.1'}).json()['quote']
        self.assertEqual((image['format'], image['model']), ('image', 'Nano Banana 2.1'))
        self.assertGreater(image['costCents'], 0)
        self.assertEqual((Generation.objects.count(), BoardAiJob.objects.count()), (0, 0))
        for body, status in (({'format': 'doc', 'prompt': 'x'}, 400), ({'format': 'stickies', 'prompt': ' '}, 400),
                             ({'format': 'stickies', 'prompt': 'x', 'processing': 'turbo'}, 400),
                             ({'format': 'image', 'prompt': 'x', 'model': 'Retired Model'}, 400)):
            with self.subTest(body=body):
                self.assertEqual(self.quote(body).status_code, status)

    def test_advanced_processing_runs_text_on_the_stronger_model_and_images_at_2k_at_their_own_price(self):
        text = {'format': 'stickies', 'prompt': 'ideas for a teaser'}
        basic = self.quote({**text, 'processing': 'basic'}).json()['quote']
        advanced = self.quote({**text, 'processing': 'advanced'}).json()['quote']
        self.assertEqual(basic, self.quote(text).json()['quote'])      # basic is the default
        self.assertEqual(advanced, {'format': 'stickies', 'processing': 'advanced', 'model': f'Gemini ({ADVANCED_MODEL})',
                                    'costCents': self.expected_cost('ideas for a teaser', ADVANCED_MODEL, 1000)})
        self.assertGreater(advanced['costCents'], basic['costCents'])
        with patch.dict('os.environ', {'AGENT_LLM_MODEL_ADVANCED': 'gemini-3-pro'}):
            self.assertEqual(self.quote({**text, 'processing': 'advanced'}).json()['quote']['model'], 'Gemini (gemini-3-pro)')
        image = {'format': 'image', 'prompt': 'a lantern', 'model': 'Nano Banana 2.1'}
        image_basic = self.quote(image).json()['quote']['costCents']
        self.assertEqual(self.quote({**image, 'processing': 'advanced'}).json()['quote']['costCents'], int(image_basic * 1.5 + .5))

        job = self.submit({**text, 'processing': 'advanced'}).json()['job']
        row = Generation.objects.get(pk=job['generationId'])
        self.assertEqual((row.model, row.cost_cents, row.submission_input['model']), (f'Gemini ({ADVANCED_MODEL})', advanced['costCents'], ADVANCED_MODEL))
        with FakeProviders() as fake:
            self.assertEqual(self.run_worker(job['generationId'])['kind'], 'succeeded')
        self.assertEqual([call for call in fake.calls if 'generateContent' in call[1]],
                         [('POST', f'generativelanguage.googleapis.com/v1beta/models/{ADVANCED_MODEL}:generateContent')])
        self.assertEqual(fake.board_payloads, [stickies_body('ideas for a teaser')])
        picture = self.submit({**image, 'processing': 'advanced'}, key='board-key-advanced-image').json()['job']
        self.assertEqual(Generation.objects.get(pk=picture['generationId']).resolution, '2K')

    def test_an_image_takes_the_library_settings_and_prices_and_stores_them_like_the_library(self):
        image = {'format': 'image', 'prompt': 'a lantern', 'model': 'Nano Banana Pro', 'aspectRatio': '16:9'}
        costs = {resolution: self.quote({**image, 'resolution': resolution}).json()['quote']['costCents']
                 for resolution in ('1K', '2K', '4K')}
        self.assertLess(costs['1K'], costs['2K'])
        self.assertLess(costs['2K'], costs['4K'])
        job = self.submit({**image, 'resolution': '4K'}).json()['job']
        row = Generation.objects.get(pk=job['generationId'])
        self.assertEqual((row.model, row.aspect_ratio, row.resolution, row.cost_cents), ('Nano Banana Pro', '16:9', '4K', costs['4K']))
        self.assertEqual((job['model'], job['aspectRatio'], job['resolution']), ('Nano Banana Pro', '16:9', '4K'))
        # The same request with another resolution is another job, not a replay of the first.
        other = self.submit({**image, 'resolution': '1K'}, key='board-key-1k')
        self.assertEqual(other.status_code, 201, other.content)
        self.assertNotEqual(other.json()['job']['id'], job['id'])
        self.assertEqual(Generation.objects.get(pk=other.json()['job']['generationId']).resolution, '1K')
        # An explicit resolution wins over the legacy processing choice, and bad values are refused before anything is stored.
        both = self.submit({**image, 'resolution': '1K', 'processing': 'advanced'}, key='board-key-both').json()['job']
        self.assertEqual(Generation.objects.get(pk=both['generationId']).resolution, '1K')
        count = Generation.objects.count()
        for bad in ({'resolution': 2}, {'resolution': ''}, {'aspectRatio': 7}, {'model': ['Nano Banana Pro']}):
            with self.subTest(bad=bad):
                self.assertEqual(self.quote({**image, **bad}).status_code, 400)
                self.assertEqual(self.submit({**image, **bad}, key='board-key-bad').status_code, 400)
        self.assertEqual(Generation.objects.count(), count)

    def test_a_refinement_pre_fills_from_the_image_and_takes_any_setting_the_request_changes(self):
        job = self.submit({'format': 'image', 'prompt': 'a lantern', 'model': 'Nano Banana 2.1', 'aspectRatio': '16:9',
                           'resolution': '2K'}).json()['job']
        row = Generation.objects.get(pk=job['generationId'])
        url = self.storage.upload_buffer(b'png-bytes', f'generations/{row.id}/master.png', 'png')
        Generation.objects.filter(pk=row.id).update(status='succeeded', url=url, completed_at=now(), updated_at=now())
        sent = {'format': 'image', 'prompt': 'make it night', 'parentJobId': job['id'], 'model': 'Nano Banana 2.1', 'aspectRatio': '16:9',
                'resolution': '1K'}
        edit = Generation.objects.get(pk=self.submit(sent, key='board-key-refine-1k').json()['job']['generationId'])
        self.assertEqual((edit.model, edit.aspect_ratio, edit.resolution, len(edit.reference_images or [])), ('Nano Banana 2.1', '16:9', '1K', 1))
        quoted = self.quote(sent).json()['quote']
        self.assertEqual((quoted['model'], quoted['costCents']), ('Nano Banana 2.1', edit.cost_cents))
        # A request that names no settings still inherits the model and ratio.
        bare = Generation.objects.get(pk=self.submit({'format': 'image', 'prompt': 'again', 'parentJobId': job['id']},
                                                      key='board-key-refine-bare').json()['job']['generationId'])
        self.assertEqual((bare.model, bare.aspect_ratio), ('Nano Banana 2.1', '16:9'))

    def test_a_submission_queues_one_text_job_and_a_replayed_key_returns_it(self):
        first = self.submit({'format': 'stickies', 'prompt': 'five ideas for a teaser'})
        self.assertEqual(first.status_code, 201, first.content)
        job = first.json()['job']
        self.assertEqual((job['format'], job['status'], job['prompt']), ('stickies', 'queued', 'five ideas for a teaser'))
        again = self.submit({'format': 'stickies', 'prompt': 'five ideas for a teaser'})
        self.assertEqual((again.status_code, again.json()['job']['id']), (201, job['id']))
        self.assertEqual((Generation.objects.count(), BoardAiJob.objects.count()), (1, 1))
        row = Generation.objects.get()
        self.assertEqual((str(row.id), row.kind, row.status, row.model, row.created_via, row.user_id, row.project_id),
                         (job['generationId'], 'text', 'queued', f'Gemini ({MODEL})', 'board', self.actor_id, None))
        self.assertEqual(row.cost_cents, self.expected_cost('five ideas for a teaser'))
        self.assertEqual(row.submission_input, board_formats.submission_input('stickies', MODEL, [{'role': 'user', 'text': 'five ideas for a teaser'}]))
        self.assertIsNone(row.permanent_name)
        # The same key with other values is a conflict, not a second job; a submission without a key is refused.
        changed = self.submit({'format': 'stickies', 'prompt': 'six ideas'})
        self.assertEqual((changed.status_code, changed.json()['code']), (409, 'IDEMPOTENCY_PAYLOAD_MISMATCH'))
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'x'}, key=None).json()['code'], 'IDEMPOTENCY_KEY_REQUIRED')
        self.assertEqual(Generation.objects.count(), 1)
        # A text job is not library media: no scope lists or counts it.
        self.assertEqual(reads.count_library({})['allAssets'], 0)
        self.assertEqual(self.client.get('/api/history').json().get('items', []), [])

    def test_the_worker_runs_the_job_once_against_the_provider_and_the_board_reads_the_notes(self):
        job = self.submit({'format': 'stickies', 'prompt': 'five ideas for a teaser'}).json()['job']
        with FakeProviders() as fake:
            self.assertEqual(self.run_worker(job['generationId'])['kind'], 'succeeded')
            # A second worker pass finds nothing to run: the job is never submitted twice.
            self.assertEqual(self.run_worker(job['generationId'])['kind'], 'unclaimed')
        self.assertEqual(fake.board_payloads, [stickies_body('five ideas for a teaser')])
        self.assertEqual([call for call in fake.calls if 'generateContent' in call[1]],
                         [('POST', 'generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent')])
        (read,) = self.jobs(job['id'])
        self.assertEqual((read['status'], read['result']), ('succeeded', {'notes': BOARD_NOTES}))
        row = Generation.objects.get(pk=job['generationId'])
        self.assertEqual((row.output, row.url, row.permanent_name), ({'notes': BOARD_NOTES}, None, None))
        self.assertEqual(reads.count_library({})['allAssets'], 0)

    def test_an_unusable_or_refused_answer_fails_the_job_without_a_retry(self):
        from apps.generation.failure_copy import BUSY, TEXT_UNUSABLE
        cases = ((200, {'candidates': [{'content': {'parts': [{'text': 'Here are some ideas!'}]}, 'finishReason': 'STOP'}]}, TEXT_UNUSABLE),
                 (429, {'error': {'code': 429, 'message': 'quota'}}, BUSY))
        for index, (status, payload, message) in enumerate(cases):
            with self.subTest(status=status):
                job = self.submit({'format': 'stickies', 'prompt': f'ideas {index}'}, key=f'board-key-fail-{index}').json()['job']
                with FakeProviders() as fake:
                    fake.faults = [{'match': GEMINI_PATH, 'status': status, 'payload': payload, 'count': 5}]
                    self.assertEqual(self.run_worker(job['generationId'])['kind'], 'failed')
                self.assertEqual(len([call for call in fake.calls if 'generateContent' in call[1]]), 1)
                (read,) = self.jobs(job['id'])
                self.assertEqual(read['status'], 'failed')
                self.assertTrue(read['error'].startswith(message), read['error'])
                self.assertNotIn('result', read)
        throttled = Generation.objects.get(pk=self.jobs(job['id'])[0]['generationId'])
        self.assertTrue(any(isinstance(entry, dict) and entry.get('unbilled') for entry in throttled.provider_responses))

    def test_a_refinement_sends_the_previous_result_and_only_a_finished_result_can_be_refined(self):
        job = self.submit({'format': 'stickies', 'prompt': 'five ideas for a teaser'}).json()['job']
        early = self.submit({'format': 'stickies', 'prompt': 'shorter', 'parentJobId': job['id']}, key='board-key-early')
        self.assertEqual((early.status_code, early.json()['code']), (409, 'PARENT_NOT_READY'))
        with FakeProviders():
            self.run_worker(job['generationId'])
        refined = self.submit({'format': 'stickies', 'prompt': 'make them shorter', 'parentJobId': job['id']}, key='board-key-refine').json()['job']
        self.assertEqual(refined['parentJobId'], job['id'])
        turns = Generation.objects.get(pk=refined['generationId']).submission_input['turns']
        stored = [{key: note[key] for key in ('fill', 'text', 'color')} for note in BOARD_NOTES]    # jsonb's key order
        self.assertEqual(turns, [{'role': 'user', 'text': 'five ideas for a teaser'},
                                 {'role': 'model', 'text': json.dumps({'notes': stored}, ensure_ascii=False, separators=(',', ':'))},
                                 {'role': 'user', 'text': 'make them shorter'}])
        with FakeProviders() as fake:
            self.assertEqual(self.run_worker(refined['generationId'])['kind'], 'succeeded')
        self.assertEqual(fake.board_payloads[0]['contents'][1]['role'], 'model')
        # A refinement of another format, or of a job on another board, is not found.
        other = CanvasBoard.objects.create(id=uuid.uuid4(), project_id=self.project.id, name='Other', data={}, created_at=1, updated_at=1)
        with override_settings(VEEVEE_MEDIA_STORAGE=self.storage):
            response = self.client.post(f'/api/canvas-boards/{other.id}/ai-jobs', {'format': 'stickies', 'prompt': 'x', 'parentJobId': job['id']},
                                        content_type='application/json', HTTP_IDEMPOTENCY_KEY='board-key-other')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.submit({'format': 'image', 'prompt': 'x', 'parentJobId': job['id']}, key='board-key-format').status_code, 404)

    def test_the_image_format_queues_an_image_generation_in_the_boards_project_and_refines_from_it(self):
        response = self.submit({'format': 'image', 'prompt': 'a lantern on a pier', 'model': 'Nano Banana 2.1', 'aspectRatio': '16:9'})
        self.assertEqual(response.status_code, 201, response.content)
        job = response.json()['job']
        row = Generation.objects.get(pk=job['generationId'])
        self.assertEqual((row.kind, row.model, row.aspect_ratio, row.project_id, row.created_via, row.prompt),
                         ('image', 'Nano Banana 2.1', '16:9', self.project.id, 'board', 'a lantern on a pier'))
        self.assertEqual(reads.count_library({})['allAssets'], 1)      # a board image is ordinary library media
        url = self.storage.upload_buffer(b'png-bytes', f'generations/{row.id}/master.png', 'png')
        Generation.objects.filter(pk=row.id).update(status='succeeded', url=url, completed_at=now(), updated_at=now())
        (read,) = self.jobs(job['id'])
        self.assertEqual(read['result'], {'url': url, 'aspectRatio': '16:9'})
        refined = self.submit({'format': 'image', 'prompt': 'make it night', 'parentJobId': job['id']}, key='board-key-image-refine')
        self.assertEqual(refined.status_code, 201, refined.content)
        edit = Generation.objects.get(pk=refined.json()['job']['generationId'])
        # The refinement edits that image: same model and shape, the image as its reference.
        self.assertEqual((edit.kind, edit.prompt, edit.model, edit.aspect_ratio, len(edit.reference_images or [])),
                         ('image', 'make it night', 'Nano Banana 2.1', '16:9', 1))
        quoted = self.quote({'format': 'image', 'prompt': 'make it night', 'parentJobId': job['id']}).json()['quote']
        self.assertEqual((quoted['model'], quoted['costCents']), ('Nano Banana 2.1', edit.cost_cents))
        explicit = self.submit({'format': 'image', 'prompt': 'square it', 'parentJobId': job['id'], 'aspectRatio': '1:1'},
                               key='board-key-image-square').json()['job']
        self.assertEqual(Generation.objects.get(pk=explicit['generationId']).aspect_ratio, '1:1')

    def test_placing_a_result_is_recorded_once(self):
        job = self.submit({'format': 'stickies', 'prompt': 'ideas'}).json()['job']
        path = f"{self.base}/{job['id']}"
        early = self.client.patch(path, {'placedNodeIds': ['n1']}, content_type='application/json')
        self.assertEqual((early.status_code, early.json()['code']), (409, 'NOT_READY'))
        with FakeProviders():
            self.run_worker(job['generationId'])
        self.assertEqual([item['id'] for item in self.jobs()], [job['id']])     # unplaced results come back after a reload
        placed = self.client.patch(path, {'placedNodeIds': ['n1', 'n2']}, content_type='application/json')
        self.assertEqual((placed.status_code, placed.json()['job']['placedNodeIds']), (200, ['n1', 'n2']))
        again = self.client.patch(path, {'placedNodeIds': ['n3']}, content_type='application/json')
        self.assertEqual((again.status_code, again.json()['code']), (409, 'ALREADY_PLACED'))
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.client.patch(path, {'placedNodeIds': 'n1'}, content_type='application/json').status_code, 400)
        # The owner's finished results of the last day stay listed, placed or not, so the board can place them again.
        pending = self.submit({'format': 'stickies', 'prompt': 'more ideas'}, key='board-key-pending').json()['job']
        recent = self.client.get(self.base, {'recent': '1'}).json()['jobs']
        self.assertEqual([(item['id'], item['status'], item['result']) for item in recent], [(job['id'], 'succeeded', {'notes': BOARD_NOTES})])
        self.assertNotIn(pending['id'], [item['id'] for item in recent])
        BoardAiJob.objects.filter(pk=job['id']).update(created_at=now() - 25 * 60 * 60 * 1000)
        self.assertEqual(self.client.get(self.base, {'recent': '1'}).json()['jobs'], [])
        self.assertEqual(self.client.patch(f'{self.base}/{uuid.uuid4()}', {'placedNodeIds': []}, content_type='application/json').status_code, 404)
        # Deleting the board deletes its jobs; the generation stays.
        self.board.delete()
        self.assertEqual((BoardAiJob.objects.count(), Generation.objects.count()), (0, 2))

    def test_signed_out_and_unknown_board_requests_are_refused(self):
        self.assertEqual(self.client.post(f'/api/canvas-boards/{uuid.uuid4()}/ai-jobs', {}, content_type='application/json',
                                          HTTP_IDEMPOTENCY_KEY='board-key-404').status_code, 404)
        self.assertEqual(self.client.post('/api/canvas-boards/not-a-board/ai-jobs/quote', {}, content_type='application/json').status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'x'}).status_code, 401)
        self.assertEqual(self.client.get(self.base).status_code, 401)

    def test_an_admin_can_switch_board_ai_off_and_nothing_is_queued(self):
        from apps.admin_dashboard import workspace
        workspace.save(workspace.FEATURES_KEY, {'board_ai': {'mode': 'none', 'userIds': []}})
        for response in (self.quote({'format': 'stickies', 'prompt': 'x'}), self.submit({'format': 'stickies', 'prompt': 'x'})):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()['code'], 'FEATURE_DISABLED')
        self.assertEqual(BoardAiJob.objects.count(), 0)
        workspace.save(workspace.FEATURES_KEY, {'board_ai': {'mode': 'users', 'userIds': [str(self.actor_id)]}})
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'x'}).status_code, 201)

    def test_only_a_user_who_can_edit_the_board_may_use_its_ai_jobs(self):
        job = self.submit({'format': 'stickies', 'prompt': 'ideas'}).json()['job']
        # Another user owns the board and gives the team view or comment access only.
        for team_role in ('view', 'comment'):
            CanvasBoard.objects.filter(pk=self.board.pk).update(team_role=team_role, created_by=uuid.uuid4())
            with self.subTest(team_role=team_role):
                self.assertEqual(self.quote({'format': 'stickies', 'prompt': 'x'}).status_code, 403)
                self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'x'}, key='board-key-viewer').status_code, 403)
                self.assertEqual(self.client.get(self.base).status_code, 403)
                self.assertEqual(self.client.patch(f"{self.base}/{job['id']}", {'placedNodeIds': []},
                                                   content_type='application/json').status_code, 403)
        # A teammate added as a board editor gets the panel back.
        from .models import BoardMember
        self.assertEqual(BoardAiJob.objects.count(), 1)
        BoardMember.objects.create(board_id=self.board.pk, user_id=self.actor_id, role='edit', created_at=1, updated_at=1)
        self.assertEqual(self.quote({'format': 'stickies', 'prompt': 'x'}).status_code, 200)
        self.assertEqual([item['id'] for item in self.jobs(job['id'])], [job['id']])
        self.assertEqual(self.client.patch(f"{self.base}/{job['id']}", {'placedNodeIds': []},
                                           content_type='application/json').status_code, 200)
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'x'}, key='board-key-editor').status_code, 201)
        self.assertEqual(BoardAiJob.objects.count(), 2)


class BoardAiSelectionTests(BoardFixture):
    """The selection formats (edit text, cluster, summarize), the generated graphs (diagram, layout) and image references."""
    ITEMS = [{'id': 'n1', 'type': 'sticky', 'text': 'teh cat'}, {'id': 'n2', 'type': 'sticky', 'text': 'a dog'}]

    def run_job(self, body, key):
        created = self.submit(body, key=key)
        self.assertEqual(created.status_code, 201, created.content)
        job = created.json()['job']
        with FakeProviders() as fake:
            self.assertEqual(self.run_worker(job['generationId'])['kind'], 'succeeded')
        (read,) = self.jobs(job['id'])
        return read, fake

    def test_each_format_runs_through_the_worker_and_returns_its_parsed_result(self):
        cases = (
            ('rewrite', {'context': self.ITEMS}, {'items': [{'id': 'n1', 'text': 'EDITED teh cat'}, {'id': 'n2', 'text': 'EDITED a dog'}]}),
            ('recolor', {'context': self.ITEMS}, {'items': [{'id': 'n1', 'color': 'purple', 'fill': ''}, {'id': 'n2', 'color': 'purple', 'fill': ''}]}),
            ('cluster', {'context': self.ITEMS}, {'groups': [{'title': 'First half', 'ids': ['n1']}, {'title': 'Second half', 'ids': ['n2']}]}),
            ('summary', {'context': self.ITEMS}, {'title': 'Summary', 'body': 'Summary of teh cat; a dog'}),
            ('layout', {}, None),
            ('diagram', {}, None),
        )
        for index, (name, extra, expected) in enumerate(cases):
            with self.subTest(format=name):
                read, fake = self.run_job({'format': name, 'prompt': f'do {name}', **extra}, f'board-key-select-{index}')
                self.assertEqual(read['format'], name)
                if expected is not None:
                    self.assertEqual(read['result'], expected)
                else:
                    self.assertTrue(read['result'])
                (payload,) = fake.board_payloads
                first = payload['contents'][0]['parts'][0]['text']
                self.assertTrue(first.startswith(f'do {name}'))
                self.assertEqual('Selected board content' in first, bool(extra))
                # The row keeps the person's own words as its prompt; the selection rides in the first turn only.
                self.assertEqual(Generation.objects.get(pk=read['generationId']).prompt, f'do {name}')

    def test_recolor_names_the_colour_asked_for_and_only_known_colours_survive(self):
        for prompt, expected in (('Change the colour of each selected object to black.', {'color': 'black', 'fill': ''}),
                                 ('make them #FF00AA', {'color': 'yellow', 'fill': '#ff00aa'})):
            with self.subTest(prompt=prompt):
                read, _ = self.run_job({'format': 'recolor', 'prompt': prompt, 'context': self.ITEMS}, f'board-key-recolor-{len(prompt)}')
                self.assertEqual(read['result'], {'items': [{'id': 'n1', **expected}, {'id': 'n2', **expected}]})
        parsed = board_formats.parse_output('recolor', json.dumps({'items': [
            {'id': 'a', 'color': 'black', 'fill': ''}, {'id': 'b', 'color': 'mauve', 'fill': '#123ABC'}, {'id': 'c', 'color': 'mauve', 'fill': 'x'},
            {'id': 'a', 'color': 'red'}, 'junk', {'id': 7, 'color': 'red'}]}))
        self.assertEqual(parsed, {'items': [{'id': 'a', 'color': 'black', 'fill': ''}, {'id': 'b', 'color': '', 'fill': '#123abc'}]})
        with self.assertRaises(board_formats.UnusableResult):
            board_formats.parse_output('recolor', json.dumps({'items': [{'id': 'a', 'color': 'mauve'}]}))
        self.assertEqual(self.submit({'format': 'recolor', 'prompt': 'make them black'}).json()['code'], 'SELECTION_REQUIRED')

    def test_selection_formats_need_a_selection_and_the_context_is_validated(self):
        self.assertEqual(self.submit({'format': 'rewrite', 'prompt': 'fix'}).json()['code'], 'SELECTION_REQUIRED')
        self.assertEqual(self.quote({'format': 'cluster', 'prompt': 'group'}).json()['code'], 'SELECTION_REQUIRED')
        for context in ([], 'text', [{'id': 'n1'}], [{'id': f'n{i}', 'text': 'x' * 2000} for i in range(8)], [{'id': 'n1', 'text': 5}]):
            with self.subTest(context=str(context)[:30]):
                response = self.quote({'format': 'rewrite', 'prompt': 'fix', 'context': context})
                self.assertEqual((response.status_code, response.json()['code']), (400, 'INVALID_CONTEXT'))
        self.assertEqual(self.quote({'format': 'image', 'prompt': 'lamp', 'context': self.ITEMS}).status_code, 400)
        self.assertEqual(Generation.objects.count(), 0)

    def test_the_selection_does_not_count_toward_the_prompt_limit_and_is_priced(self):
        plain = self.quote({'format': 'summary', 'prompt': 'short', 'context': self.ITEMS[:1]}).json()['quote']['costCents']
        big = [{'id': f'n{i}', 'type': 'sticky', 'text': 'word ' * 380} for i in range(6)]
        priced = self.quote({'format': 'summary', 'prompt': 'short', 'context': big})
        self.assertEqual(priced.status_code, 200, priced.content)
        self.assertGreaterEqual(priced.json()['quote']['costCents'], plain)

    def test_a_refinement_of_a_layout_keeps_its_first_turn(self):
        first, _ = self.run_job({'format': 'layout', 'prompt': 'a workshop'}, 'board-key-layout-1')
        refined = self.submit({'format': 'layout', 'prompt': 'add risks', 'parentJobId': first['id']}, key='board-key-layout-2')
        self.assertEqual(refined.status_code, 201, refined.content)
        turns = Generation.objects.get(pk=refined.json()['job']['generationId']).submission_input['turns']
        self.assertEqual([turn['role'] for turn in turns], ['user', 'model', 'user'])
        self.assertEqual((turns[0]['text'], turns[2]['text']), ('a workshop', 'add risks'))

    def test_a_refinement_of_a_summary_needs_no_selection_and_keeps_the_original_one(self):
        first, _ = self.run_job({'format': 'summary', 'prompt': 'sum up', 'context': self.ITEMS}, 'board-key-summary-1')
        body = {'format': 'summary', 'prompt': 'make it shorter', 'parentJobId': first['id']}
        self.assertEqual(self.quote(body).status_code, 200)
        refined = self.submit(body, key='board-key-summary-2')
        self.assertEqual(refined.status_code, 201, refined.content)
        turns = Generation.objects.get(pk=refined.json()['job']['generationId']).submission_input['turns']
        self.assertEqual([turn['role'] for turn in turns], ['user', 'model', 'user'])
        self.assertIn('teh cat', turns[0]['text'])
        self.assertEqual(turns[2]['text'], 'make it shorter')

    def test_an_image_job_takes_up_to_four_board_images_as_references(self):
        refs = ['/api/media/generations/a/master.png', '/api/media/generations/b/master.png']
        created = self.submit({'format': 'image', 'prompt': 'blend these', 'referenceImages': refs}, key='board-key-refs-1')
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(Generation.objects.get(pk=created.json()['job']['generationId']).reference_images, refs)
        for bad in ([], ['https://elsewhere.example/x.png'], refs * 3, 'x', [5]):
            with self.subTest(bad=str(bad)[:30]):
                response = self.quote({'format': 'image', 'prompt': 'blend', 'referenceImages': bad})
                self.assertEqual(response.status_code, 400)


class BoardAiAdmissionTests(BoardFixture):
    """A board text job is admitted like a Gemini image: per-user concurrency and the Gemini spend window apply."""

    def row(self, **fields):
        stamp = now()
        values = dict(id=uuid.uuid4(), kind='image', status='running', prompt='x', model='Nano Banana Pro', aspect_ratio='1:1',
                      user_id=self.actor_id, cost_cents=1, created_at=stamp - 1000, updated_at=stamp - 1000)
        values.update(fields)
        return Generation.objects.create(**values)

    def test_the_per_user_concurrency_limit_holds_a_board_job(self):
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO settings VALUES ('maxConcurrentJobs','1',0)")
        self.row()
        job = self.submit({'format': 'stickies', 'prompt': 'ideas'}).json()['job']
        with FakeProviders() as fake:
            self.assertEqual(self.run_worker(job['generationId'])['kind'], 'not_admitted')
        self.assertEqual(fake.board_payloads, [])
        self.assertTrue(admission.queue_position(job['generationId'])['heldForConcurrency'])
        # A running board job counts against the same limit as images and videos.
        Generation.objects.filter(kind='image').update(status='succeeded')
        Generation.objects.filter(pk=job['generationId']).update(status='running')
        image = self.row(status='queued', created_at=now())
        self.assertTrue(admission.queue_position(image.id)['heldForConcurrency'])

    def test_the_gemini_spend_window_holds_a_board_job_and_counts_its_cost(self):
        self.row(status='succeeded', cost_cents=9, updated_at=now())
        job = self.submit({'format': 'stickies', 'prompt': 'ideas'}).json()['job']
        with patch.dict('os.environ', {'GEMINI_SPEND_LIMIT_CENTS': '10'}), FakeProviders() as fake:
            self.assertEqual(self.run_worker(job['generationId'])['kind'], 'not_admitted')
            (read,) = self.jobs(job['id'])
        self.assertEqual(fake.board_payloads, [])
        self.assertEqual((read['status'], read['heldReason']), ('queued', admission.HELD_MESSAGE))
        # The other way round: a board job's spend holds the next Gemini image.
        Generation.objects.all().delete()
        self.row(kind='text', model=f'Gemini ({MODEL})', status='succeeded', cost_cents=9, updated_at=now())
        image = self.row(status='queued', created_at=now())
        with patch.dict('os.environ', {'GEMINI_SPEND_LIMIT_CENTS': '10'}):
            self.assertTrue(admission.queue_position(image.id)['heldForBudget'])
            self.assertIsNone(admission.admit_job(image.id))


class BoardAiAllowanceTests(BoardFixture):
    """The monthly Create with AI allowance (admin limit boardAiMonthlyCapCents) is enforced on submit."""

    def set_cap(self, value, user=False):
        from apps.admin_dashboard.models import AppSetting, UserLimit
        if user:
            UserLimit.objects.create(user_id=self.actor_id, key='boardAiMonthlyCapCents', value=str(value), updated_at=1)
        else:
            AppSetting.objects.create(key='boardAiMonthlyCapCents', value=str(value), updated_at=1)

    def board_row(self, cost, created_at=None):
        stamp = now()
        return Generation.objects.create(id=uuid.uuid4(), kind='text', status='succeeded', prompt='x', model='Gemini', aspect_ratio='',
                                         user_id=self.actor_id, cost_cents=cost, created_via='board',
                                         created_at=created_at or stamp, updated_at=stamp)

    def test_no_cap_applies_until_an_admin_sets_one(self):
        self.board_row(5000)
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'ideas'}).status_code, 201)

    def test_a_job_over_the_remaining_allowance_is_refused_and_stores_nothing(self):
        self.set_cap(10)
        self.board_row(10)
        response = self.submit({'format': 'stickies', 'prompt': 'ideas'})
        self.assertEqual((response.status_code, response.json()['code']), (429, 'AI_ALLOWANCE_REACHED'))
        self.assertNotIn('\u2014', response.json()['error'])
        self.assertEqual((Generation.objects.count(), BoardAiJob.objects.count()), (1, 0))

    def test_a_per_user_cap_overrides_the_global_one_and_last_months_spend_does_not_count(self):
        from . import ai_allowance
        self.set_cap(1)
        self.set_cap(1000, user=True)
        self.board_row(500, created_at=ai_allowance.month_start_ms() - 1000)
        self.board_row(10)
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'ideas'}).status_code, 201)
        self.assertEqual(ai_allowance.status(self.actor_id)['capCents'], 1000)

    def test_deleted_board_jobs_keep_counting_against_the_allowance_except_free_ones(self):
        from apps.generation.history_writes import keep_cost
        from . import ai_allowance
        rows = [self.board_row(40), self.board_row(25)]
        free = self.board_row(0)
        Generation.objects.filter(pk=free.pk).update(cost_basis='not_billed')
        free.refresh_from_db()
        self.board_row(10)
        for row in [*rows, free]:
            keep_cost(row, self.actor_id)
            row.delete()
        self.assertEqual(ai_allowance.spent_cents(self.actor_id), 40 + 25 + 10)
        self.set_cap(75)
        response = self.submit({'format': 'stickies', 'prompt': 'ideas'})
        self.assertEqual((response.status_code, response.json()['code']), (429, 'AI_ALLOWANCE_REACHED'))

    def test_concurrent_submissions_cannot_overshoot_the_monthly_allowance(self):
        from . import ai_allowance
        self.quote({'format': 'stickies', 'prompt': 'ideas'})  # seeds pricing rows so the threads only contend on the allowance
        self.set_cap(self.expected_cost('ideas') + self.expected_cost('ideas') // 2)
        real, barrier, results = ai_allowance.exceeded, threading.Barrier(2, timeout=5), []

        def exceeded_after_both_read(*args, **kwargs):
            state = real(*args, **kwargs)
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return state

        def submit_on_thread(key):
            client = Client()
            client.cookies, client.defaults = self.client.cookies, self.client.defaults
            try:
                response = client.post(self.base, {'format': 'stickies', 'prompt': 'ideas'}, content_type='application/json',
                                       HTTP_IDEMPOTENCY_KEY=key)
                results.append((response.status_code, response.json().get('code')))
            finally:
                connection.close()

        # override_settings is process-global: entering it once here, not per thread, keeps the unwind order deterministic.
        with override_settings(VEEVEE_MEDIA_STORAGE=self.storage), patch.object(ai_allowance, 'exceeded', exceeded_after_both_read):
            threads = [threading.Thread(target=submit_on_thread, args=(key,)) for key in ('board-key-0001', 'board-key-0002')]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(results, key=lambda item: item[0]), [(201, None), (429, 'AI_ALLOWANCE_REACHED')])
        self.assertEqual(BoardAiJob.objects.count(), 1)

    def test_a_replayed_request_returns_its_job_even_when_the_cap_is_now_reached(self):
        first = self.submit({'format': 'stickies', 'prompt': 'ideas'}).json()['job']
        self.set_cap(1)
        again = self.submit({'format': 'stickies', 'prompt': 'ideas'})
        self.assertEqual((again.status_code, again.json()['job']['id']), (201, first['id']))


class BoardAiSwitchTests(BoardFixture):
    """The admin switch boardAiEnabled turns Create with AI off for everyone or for one user."""

    def set_switch(self, value, user=False):
        from apps.admin_dashboard.models import AppSetting, UserLimit
        if user:
            UserLimit.objects.create(user_id=self.actor_id, key='boardAiEnabled', value=str(value), updated_at=1)
        else:
            AppSetting.objects.create(key='boardAiEnabled', value=str(value), updated_at=1)

    def test_the_feature_is_on_until_an_admin_turns_it_off(self):
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'ideas'}).status_code, 201)

    def test_a_global_off_refuses_the_job_and_stores_nothing(self):
        self.set_switch(0)
        response = self.submit({'format': 'stickies', 'prompt': 'ideas'})
        self.assertEqual((response.status_code, response.json()['code']), (403, 'AI_DISABLED'))
        self.assertNotIn('\u2014', response.json()['error'])
        self.assertEqual((Generation.objects.count(), BoardAiJob.objects.count()), (0, 0))

    def test_a_per_user_on_overrides_a_global_off(self):
        self.set_switch(0)
        self.set_switch(1, user=True)
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'ideas'}).status_code, 201)

    def test_a_per_user_off_blocks_that_user_only(self):
        self.set_switch(0, user=True)
        self.assertEqual(self.submit({'format': 'stickies', 'prompt': 'ideas'}).status_code, 403)


class BoardAiPaidGuardTests(BoardFixture):
    @contextlib.contextmanager
    def guard(self, ledger, config=UNLIMITED):
        real_cursor = connection.cursor
        try:
            with override_settings(VEEVEE_PAID_GUARD=config), \
                    patch.object(connection, 'cursor', lambda *args, **kwargs: LedgerCursor(real_cursor(*args, **kwargs), ledger)):
                yield
        finally:
            paid_guard.STATE.active = None
            paid_guard.STATE.api_error = None

    def test_a_held_budget_refuses_the_submission_and_stores_nothing(self):
        with self.guard({}, LIMITED):
            response = self.submit({'format': 'stickies', 'prompt': 'ideas'})
        self.assertEqual((response.status_code, response.json()['code']), (409, 'PREVIEW_PAID_BUDGET_HOLD'))
        self.assertEqual((Generation.objects.count(), BoardAiJob.objects.count(), OrganizationIdempotencyKey.objects.count()), (0, 0, 0))

    def test_the_job_is_registered_with_its_row_and_claims_one_exact_submission(self):
        ledger = {}
        with self.guard(ledger):
            job = self.submit({'format': 'stickies', 'prompt': 'ideas'}).json()['job']
            self.assertEqual(ledger[job['generationId']]['state'], 'RESERVED')
            with FakeProviders() as fake:
                self.assertEqual(self.run_worker(job['generationId'])['kind'], 'succeeded')
            self.assertEqual(ledger[job['generationId']]['state'], 'SUBMITTING')
            self.assertEqual(fake.board_payloads, [stickies_body('ideas')])
            # Forced back into the queue, the spent claim refuses it before any request.
            Generation.objects.filter(pk=job['generationId']).update(status='queued', output=None, completed_at=None)
            with FakeProviders() as fake, self.assertRaises(RuntimeError):
                self.run_worker(job['generationId'])
            self.assertEqual(fake.board_payloads, [])


class BoardAiJobMigrationTests(TransactionTestCase):
    def test_upgrade_adds_the_jobs_table_and_keeps_existing_boards(self):
        from django.db.migrations.executor import MigrationExecutor
        executor = MigrationExecutor(connection)
        final = executor.loader.graph.leaf_nodes()
        previous = [node for node in final if node[0] != 'canvas'] + [('canvas', '0005_boardactivity')]
        identifier = uuid.uuid4()
        try:
            executor.migrate(previous)
            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass('public.canvas_board_ai_jobs')")
                self.assertIsNone(cursor.fetchone()[0])
            old = executor.loader.project_state(previous).apps.get_model('canvas', 'CanvasBoard')
            old.objects.create(id=identifier, project_id=uuid.uuid4(), name='Kept', data={'version': 1, 'nodes': []}, created_at=1, updated_at=2)
            executor = MigrationExecutor(connection)
            self.assertEqual([(m.app_label, m.name) for m, backward in executor.migration_plan(final)],
                             [('canvas', '0006_boardaijob'), ('canvas', '0007_canvasboardsave_changes'), ('canvas', '0008_customshapepack'),
                              ('canvas', '0009_work_records'), ('canvas', '0010_work_permissions'), ('canvas', '0011_work_relation_kinds'), ('canvas', '0012_boardmedia'), ('canvas', '0013_board_templates'), ('canvas', '0014_collaboration'), ('canvas', '0015_facilitation'), ('canvas', '0016_talktrack'), ('canvas', '0017_sidekicks_flows'), ('canvas', '0018_boardcaption'), ('canvas', '0019_format_payloads'), ('canvas', '0020_notification_push_cutoff')])
            executor.migrate(final)
            board = CanvasBoard.objects.get(pk=identifier)
            self.assertEqual((board.name, board.data, board.updated_at), ('Kept', {'version': 1, 'nodes': []}, 2))
            BoardAiJob.objects.create(id=uuid.uuid4(), board=board, user_id=uuid.uuid4(), format='stickies', prompt='x',
                                      generation_id=uuid.uuid4(), created_at=1, updated_at=1)
            with connection.cursor() as cursor:
                cursor.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'canvas_board_ai_jobs' ORDER BY indexname")
                self.assertEqual([row[0] for row in cursor.fetchall()],
                                 ['canvas_ai_jobs_board_user_idx', 'canvas_ai_jobs_chat_idx', 'canvas_ai_jobs_parent_idx', 'canvas_board_ai_jobs_generation_id_key',
                                  'canvas_board_ai_jobs_pkey'])
            self.assertFalse(MigrationExecutor(connection).migration_plan(final))
        finally:
            MigrationExecutor(connection).migrate(final)
