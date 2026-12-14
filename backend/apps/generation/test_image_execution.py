import base64
import io
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase
from PIL import Image

from apps.generation.services.image_execution import Dependencies, execute_image, bounded_best_of, TASK_WAIT_MS
from apps.integrations.errors import MediaTooLargeError
from apps.integrations.remote import IMAGE_RESULT_MAX_BYTES
from apps.integrations.transport import ProviderError
from apps.generation.services.deadline import QueueExecutionDeadlineError
from apps.media.storage import MemoryAdapter, StorageService


def png(color='red', size=(400, 300)):
    buffer = io.BytesIO()
    Image.new('RGB', size, color).save(buffer, format='PNG')
    return buffer.getvalue()


class Signal:
    def __init__(self):
        self.cancelled = False
        self.waits = []
    def check(self):
        if self.cancelled:
            raise QueueExecutionDeadlineError()
    def wait(self, ms):
        self.check()
        self.waits.append(ms)


class ImageExecutionTests(TestCase):
    """A TestCase: ByteDance jobs are priced from the provider rate table."""
    def setUp(self):
        self.item = SimpleNamespace(id='fixture', model='Nano Banana Pro', prompt='Original prompt',
            aspect_ratio='1:1', resolution='2K', reference_images=[], seed=10, draft_task_id=None,
            cost_cents=5, cost_basis='estimated', project_id=None, user_id=None, task_id=None,
            created_at=1, submitted_at=None)
        self.signal = Signal()
        self.adapter = MemoryAdapter()
        self.storage = StorageService(self.adapter)
        self.deps = Dependencies()
        self.deps.assets, self.deps.pricing = [], []
        self.deps.storage = lambda: self.storage
        self.deps.assemble = Mock(return_value={'instruction': 'Original prompt', 'groups': []})
        self.deps.gemini_generate = Mock(return_value={'mimeType': 'image/png', 'base64': base64.b64encode(png()).decode()})
        self.deps.now = lambda: 1234
        self.deps.random_seed = lambda: 42
        self.env = {}

    def execute(self, **options):
        return execute_image(self.item, signal=self.signal, dependencies=self.deps, env=self.env, **options)

    def stored(self, ext='png'):
        keys = [key for key in self.adapter.objects if key.startswith('generations/fixture/') and key.endswith('.' + ext)]
        return self.storage.read(keys[-1])

    def face(self):
        self.deps.assemble.return_value['judgeFace'] = {'mimeType': 'image/png', 'data': 'face'}

    def test_nb3_custom_rgba_master_and_grounding_survive_execution(self):
        output = io.BytesIO()
        Image.new('RGBA', (1920, 1080), (255, 0, 0, 0)).save(output, format='PNG')
        native = output.getvalue()
        self.item.model, self.item.resolution = 'Nano Banana 3', '8K'
        options = {'dimensions': {'width': 1920, 'height': 1080}, 'background': 'transparent', 'search': 'web'}
        self.item.submission_input = {'generationOptions': options}
        source = {'url': 'https://example.org/page', 'title': 'Teapot', 'type': 'web'}
        self.deps.gemini_generate.return_value = {'base64': base64.b64encode(native).decode(), 'mimeType': 'image/png',
            'groundingSources': [source], 'searchEntryPoint': '<div class="chip">teapot</div>'}
        self.env['POST_CRISPEN'] = '1'
        estimate = self.item.cost_cents
        result = self.execute()
        self.assertEqual((result['cost_cents'], result['cost_basis']), (estimate, 'estimated'))
        self.assertEqual(result['provider_usage']['searchEntryPoint'], '<div class="chip">teapot</div>')
        self.assertEqual(self.stored(), native)
        self.assertEqual(Image.open(io.BytesIO(self.stored())).getpixel((0, 0))[3], 0)
        from apps.media.derivatives import encode_tiers_from_bytes
        preview = encode_tiers_from_bytes(native, widths=[256])[256]
        self.assertEqual(Image.open(io.BytesIO(preview)).getpixel((0, 0))[3], 0)
        self.assertEqual(result['provider_usage']['groundingSources'], [source])
        self.assertEqual(self.deps.gemini_generate.call_args.args[0]['options'], options)
        self.assertNotIn('aspectRatio', self.deps.assemble.call_args.args[3])

    def test_single_original_bytes_ratio_seed_and_no_item_mutation(self):
        original = vars(self.item).copy()
        result = self.execute()
        self.assertEqual(self.stored(), png())
        self.assertEqual(result['aspect_ratio'], '4:3')
        self.assertEqual(result['cost_cents'], 5)
        self.assertEqual(result['updated_at'], 1234)
        self.assertEqual(vars(self.item), original)
        self.assertIsNone(result['judge_score'])

    def test_generated_seed_and_resolution_alias(self):
        self.item.seed, self.item.resolution = None, '1080p'
        self.assertEqual(self.execute()['seed'], 42)
        self.assertEqual(self.deps.gemini_generate.call_args.args[0]['imageSize'], '2K')

    def test_finished_gemini_job_logs_response_bytes_and_stored_dimensions(self):
        import json
        self.item.aspect_ratio = '4:3'
        self.deps.gemini_generate.return_value = {**self.deps.gemini_generate.return_value, 'responseBytes': 17518539}
        with self.assertLogs('veevee.generation.gemini', 'INFO') as logged:
            self.execute()
        self.assertEqual([json.loads(record.getMessage()) for record in logged.records],
            [{'event': 'gemini_image_finished', 'version': 1, 'generationId': 'fixture', 'model': 'Nano Banana Pro',
              'imageSize': '2K', 'aspectRatio': '4:3', 'responseBytes': [17518539], 'width': 400, 'height': 300}])
        # Best-of lists every response it kept; a provider without the figure logs null for it.
        self.face()
        self.env['FACE_BEST_OF'] = '2'
        self.item.resolution = '4K'
        self.deps.gemini_generate.side_effect = [self.deps.gemini_generate.return_value,
            {'mimeType': 'image/png', 'base64': base64.b64encode(png('blue', (800, 600))).decode()}]
        self.deps.judge_identity = Mock(side_effect=[20, 81])
        with self.assertLogs('veevee.generation.gemini', 'INFO') as logged:
            self.execute()
        line = json.loads(logged.records[0].getMessage())
        self.assertEqual((line['imageSize'], line['responseBytes'], line['width'], line['height']), ('4K', [17518539, None], 800, 600))

    def test_bounded_bestof_and_defaults(self):
        self.assertEqual([bounded_best_of('20', size) for size in ('1K', '2K', '4K')], [4, 3, 2])
        self.assertEqual(bounded_best_of(None, '1K'), 2)
        self.assertEqual(bounded_best_of('bad', '1K'), 2)
        self.assertEqual(bounded_best_of('1.5', '1K'), 2)
        self.assertEqual(bounded_best_of('-2', '1K'), 1)

    def test_bestof_partial_failure_bills_successes_selects_identity_and_cleans_disk(self):
        self.face()
        self.env['FACE_BEST_OF'] = '4'
        blue = png('blue')
        self.deps.gemini_generate.side_effect = [self.deps.gemini_generate.return_value,
            ValueError('transient'), {'mimeType':'image/png','base64':base64.b64encode(blue).decode()}]
        self.deps.judge_identity = Mock(side_effect=[20, 81])
        directories = []
        def directory(**kwargs):
            temp = tempfile.TemporaryDirectory(**kwargs)
            directories.append(temp.name)
            return temp
        self.deps.temporary_directory = directory
        result = self.execute()
        self.assertEqual(self.stored(), blue)
        self.assertEqual(result['cost_cents'], 10)
        self.assertEqual(result['judge_score'], {'identity':81})
        self.assertEqual([call.args[0]['seed'] for call in self.deps.gemini_generate.call_args_list], [10,11,12])
        self.assertTrue(all(not Path(path).exists() for path in directories))

    def test_composite_identity_floor_and_failopen_tie(self):
        self.face()
        self.env.update(FACE_BEST_OF='3', JUDGE_COMPOSITE='1')
        self.deps.judge_candidate = Mock(side_effect=[{'identity':90,'prominence':10,'sharpness':10},
            {'identity':83,'prominence':80,'sharpness':80}, {'identity':81,'prominence':100,'sharpness':100}])
        self.assertEqual(self.execute()['judge_score']['identity'], 83)
        self.deps.judge_candidate.side_effect = [None, None, None]
        self.assertIsNone(self.execute()['judge_score'])

    def test_all_candidates_fail_no_master_and_original_error(self):
        self.face()
        self.deps.gemini_generate.side_effect = ValueError('all failed')
        with self.assertRaisesMessage(ValueError, 'all failed'):
            self.execute()
        self.assertFalse(any(key.startswith('generations/fixture/') for key in self.adapter.objects))

    def test_cancel_after_provider_prevents_storage_and_cleans_spool(self):
        self.face()
        paths = []
        def directory(**kwargs):
            value = tempfile.TemporaryDirectory(**kwargs)
            paths.append(value.name)
            return value
        self.deps.temporary_directory = directory
        def cancelled(*args, **kwargs):
            self.signal.cancelled = True
            return self.deps.gemini_generate.return_value
        self.deps.gemini_generate.side_effect = cancelled
        with self.assertRaises(QueueExecutionDeadlineError):
            self.execute()
        self.assertFalse(any(key.startswith('generations/fixture/') for key in self.adapter.objects))
        self.assertTrue(all(not Path(path).exists() for path in paths))

    def test_crispen_flag_is_explicit_and_receives_selected_bytes(self):
        self.deps.crispen = Mock(return_value={'mimeType':'image/jpeg', 'data':base64.b64encode(b'original-jpeg-fixture').decode()})
        self.execute()
        self.deps.crispen.assert_not_called()
        self.env['POST_CRISPEN'] = '1'
        self.execute()
        self.assertEqual(self.stored('jpg'), b'original-jpeg-fixture')

    def test_seedream_original_reference_path_dimensions_and_price(self):
        self.item.model = 'Seedream 5.0 Pro'
        self.item.reference_images = ['stored-original']
        self.deps.seedream_resolve = Mock(return_value={'prompt':'image1 original','references':['stored-original']})
        self.deps.seedream_prepare = Mock(return_value={'urls':['signed-original'], 'stable':['original','two','three']})
        self.deps.seedream_generate = Mock(return_value=png(size=(2000,1600)))
        self.assertEqual(self.execute()['cost_cents'], 10)
        self.deps.assemble.assert_not_called()
        self.assertEqual(self.deps.seedream_generate.call_args.args[0]['references'], ['signed-original'])
        self.assertEqual(self.stored(), png(size=(2000,1600)))

    def test_seedream_55_sends_its_model_background_and_prices_inputs(self):
        self.item.model = 'Seedream 5.5'
        self.item.submission_input = {'background': 'transparent'}
        self.item.reference_images = ['stored-original']
        self.deps.seedream_resolve = Mock(return_value={'prompt':'sticker','references':['stored-original']})
        self.deps.seedream_prepare = Mock(return_value={'urls':['signed-original'], 'stable':['one','two','three']})
        self.deps.seedream_generate = Mock(return_value=png(size=(2000,1600)))
        # A 3.2-megapixel output at $0.035 + 3 x $0.008 input = 5.9 cents
        self.assertEqual(self.execute()['cost_cents'], 6)
        sent = self.deps.seedream_generate.call_args.args[0]
        self.assertEqual((sent['model'], sent['background'], sent['references']), ('Seedream 5.5', 'transparent', ['signed-original']))
        self.assertEqual(self.deps.seedream_resolve.call_args.args[3], 'Seedream 5.5')

    def test_seedream_55_layer_decomposition_stores_layers_and_bills_returned_images(self):
        self.item.model = 'Seedream 5.5'
        self.item.submission_input = {'layers': {'maxImages': 30, 'textRecognition': True}}
        self.item.reference_images = ['stored-original']
        self.deps.seedream_resolve = Mock(return_value={'prompt':'split','references':['stored-original']})
        self.deps.seedream_prepare = Mock(return_value={'urls':['signed-original'], 'stable':['one']})
        ocr = {'text': 'Hi', 'lines': []}
        self.deps.seedream_generate = Mock(return_value={'base': png(size=(1000,800)), 'layers': [
            {'content': b'layer-one', 'zIndex': 1, 'size': '200x100', 'boundingBox': {'normalized': [1, 2, 3, 4]}},
            {'content': b'layer-two', 'zIndex': 2, 'size': 'bad', 'textRecognition': ocr}]})
        result = self.execute()
        # base + 2 layers at $0.02 + one $0.008 input = 6.8 cents
        self.assertEqual(result['cost_cents'], 7)
        self.assertEqual(self.deps.seedream_generate.call_args.args[0]['layers'], {'maxImages': 30, 'textRecognition': True})
        base = [key for key in self.adapter.objects if key.startswith('generations/fixture/') and '/layers/' not in key]
        self.assertEqual([self.storage.read(key) for key in base], [png(size=(1000,800))])
        first, second = result['layers']
        self.assertEqual((first['zIndex'], first['width'], first['height'], first['boundingBox']), (1, 200, 100, {'normalized': [1, 2, 3, 4]}))
        self.assertEqual((second['zIndex'], second['textRecognition'], 'width' in second), (2, ocr, False))
        keys = sorted(key for key in self.adapter.objects if key.startswith('generations/fixture/layers/'))
        self.assertEqual([self.storage.read(key) for key in keys].count(b'layer-one'), 1)
        self.assertEqual(len(keys), 2)

    def test_nano_banana_3_layers_bill_only_returned_images(self):
        from apps.admin_dashboard.default_pricing import DEFAULT_PRICING
        self.item.model, self.item.resolution, self.item.cost_cents = 'Nano Banana 3', '1K', 16
        self.item.submission_input = {'layers': {'maxImages': 4}}
        self.deps.pricing = DEFAULT_PRICING
        result = self.execute()
        self.assertNotIn('layers', result)
        self.assertEqual(result['cost_cents'], 4)
        encoded = base64.b64encode(png()).decode()
        self.deps.gemini_generate.return_value = {'mimeType': 'image/png', 'base64': encoded,
            'layers': [{'base64': encoded, 'mimeType': 'image/png', 'zIndex': 0}, {'base64': encoded, 'mimeType': 'image/png', 'zIndex': 1}]}
        result = self.execute()
        self.assertEqual((len(result['layers']), result['cost_cents']), (2, 12))

    def test_nano_banana_3_svg_layer_is_stored_as_svg_beside_raster_master(self):
        self.item.model = 'Nano Banana 3'
        self.item.submission_input = {'task': 'SVG_LAYERING'}
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
        self.deps.gemini_generate.return_value = {**self.deps.gemini_generate.return_value, 'svgBase64': base64.b64encode(svg).decode()}
        result = self.execute()
        self.assertEqual(self.stored(), png())
        (layer,) = result['layers']
        self.assertEqual((layer['mimeType'], layer['label']), ('image/svg+xml', 'Editable SVG'))
        (key,) = [key for key in self.adapter.objects if key.startswith('generations/fixture/layers/')]
        self.assertEqual(self.adapter.objects[key], (svg, 'image/svg+xml'))

    def test_single_image_result_has_no_layers_field(self):
        self.item.model = 'Seedream 5.5'
        self.deps.seedream_resolve = Mock(return_value={'prompt':'x','references':[]})
        self.deps.seedream_prepare = Mock(return_value={'urls':[], 'stable':[]})
        self.deps.seedream_generate = Mock(return_value=png())
        self.assertNotIn('layers', self.execute())

    def test_seedream_requires_dimensions(self):
        self.item.model = 'Seedream 5.0 Pro'
        self.deps.seedream_resolve = Mock(return_value={'prompt':'x','references':[]})
        self.deps.seedream_prepare = Mock(return_value={'urls':[], 'stable':[]})
        self.deps.seedream_generate = Mock(return_value=b'corrupt')
        with self.assertRaisesMessage(ValueError, 'dimensions'):
            self.execute()

    def kling(self):
        self.item.model = 'Kling Image 3.0'
        self.deps.kling_build = Mock(return_value={'prompt':'rewritten'})
        self.deps.kling_submit = Mock(return_value='accepted')
        self.deps.kling_resolve = Mock(side_effect=[{'status':'running'}, {'status':'succeeded','url':'https://fixture','unitDeduction':'10'}])
        self.deps.fetcher = Mock(return_value=(png(), 'image/png'))

    def test_oversized_image_result_is_rejected_before_storage(self):
        self.kling()
        self.deps.fetcher = Mock(side_effect=MediaTooLargeError('Provider media exceeds the configured download limit.'))
        with self.assertRaises(MediaTooLargeError):
            self.execute(on_task=lambda task: None)
        self.assertFalse(any(key.startswith('generations/fixture/') for key in self.adapter.objects))
        self.assertEqual(self.item.cost_cents, 5)

    def test_default_image_fetcher_applies_the_image_result_bound(self):
        with patch('apps.generation.services.image_execution.get_media_fetcher') as get:
            get.return_value = Mock(return_value=(b'x', 'image/png'))
            self.assertEqual(Dependencies().fetcher('https://fixture'), (b'x', 'image/png'))
        self.assertEqual(get.call_args.kwargs['max_bytes'], IMAGE_RESULT_MAX_BYTES)
        self.assertEqual(IMAGE_RESULT_MAX_BYTES, 80 * 1024 * 1024)

    def test_layered_seedream_result_with_an_oversized_layer_stores_nothing(self):
        from apps.generation.providers.seedream import _download_layers
        data = [{'url': 'https://fixture/base.png'}, {'url': 'https://fixture/one.png', 'z_index': 1}]
        fetch = Mock(side_effect=[(png(), 'image/png'), MediaTooLargeError('too big')])
        response = SimpleNamespace(status=200, text='', headers={})
        with patch('apps.generation.providers.seedream.parse_layers', return_value=[(data[0], data[0]['url']), (data[1], data[1]['url'])]):
            with self.assertRaises(ProviderError) as raised:
                _download_layers(data, response, None, fetch)
        self.assertEqual(raised.exception.code, 'output_download_failed')

    def test_kling_receipt_precedes_poll_and_reconciles(self):
        self.kling()
        calls = []
        self.deps.kling_resolve.side_effect = lambda *args, **kwargs: (calls.append('poll') or {'status':'succeeded','url':'https://fixture','unitDeduction':'10'})
        result = self.execute(on_task=lambda task: calls.append(task))
        self.assertEqual(calls, ['accepted', 'poll'])
        self.assertEqual((result['cost_cents'], result['cost_basis']), (4, 'reconciled'))
        self.deps.fetcher.assert_called_once()

    def test_kling_resume_skips_submission_assembly_and_waits(self):
        self.kling()
        self.item.task_id = 'existing'
        callback = Mock()
        self.execute(on_task=callback)
        self.deps.kling_submit.assert_not_called()
        self.deps.assemble.assert_not_called()
        callback.assert_not_called()
        self.assertEqual(self.signal.waits, [3000])
        self.assertEqual(self.deps.kling_resolve.call_args.args[0], 'existing')

    def test_kling_task_that_never_settles_is_abandoned_after_the_budget(self):
        self.kling()
        self.item.task_id = 'existing'
        self.deps.kling_resolve = Mock(return_value={'status': 'running'})
        clock = iter(range(0, 10 ** 6, 200))
        self.deps.monotonic = lambda: next(clock)
        callback = Mock()
        with self.assertRaises(ProviderError) as raised:
            self.execute(on_task=callback)
        self.assertEqual(raised.exception.code, 'task_pending')
        self.assertIsNot(getattr(raised.exception, 'terminal', False), True)
        self.deps.kling_submit.assert_not_called()
        callback.assert_not_called()
        self.assertLess(len(self.signal.waits), TASK_WAIT_MS / 3000 + 1)

    def test_receipt_is_recorded_even_if_cancellation_races_submit(self):
        self.kling()
        def accepted(*args, **kwargs):
            self.signal.cancelled = True
            return 'accepted-before-cancel'
        self.deps.kling_submit.side_effect = accepted
        callback = Mock()
        with self.assertRaises(QueueExecutionDeadlineError):
            self.execute(on_task=callback)
        callback.assert_called_once_with('accepted-before-cancel')
        self.deps.kling_resolve.assert_not_called()

    def test_higgsfield_resume_uses_existing_id_and_native_bytes(self):
        self.item.model, self.item.task_id = 'Higgsfield Soul', 'existing'
        self.deps.higgsfield_submit = Mock()
        self.deps.higgsfield_await = Mock(return_value={'status':'succeeded','url':'https://fixture'})
        self.deps.fetcher = Mock(return_value=png())
        self.execute()
        self.deps.higgsfield_submit.assert_not_called()
        self.deps.assemble.assert_not_called()
        self.deps.higgsfield_await.assert_called_once_with('existing', TASK_WAIT_MS, signal=self.signal)
        self.assertEqual(self.stored(), png())

    def test_explicit_mock_skips_provider(self):
        self.env['MOCK_GENERATION'] = '1'
        self.deps.mock_placeholder = Mock(return_value='/api/media/mock.png')
        self.assertEqual(self.execute()['url'], '/api/media/mock.png')
        self.assertEqual(self.signal.waits, [700])
        self.deps.gemini_generate.assert_not_called()

    def test_higgsfield_upload_reference_count_and_quality(self):
        for model, count, field, value in [('Higgsfield Soul', 1, 'quality', '1.5k'),
                                         ('Higgsfield Nano Banana Pro', 2, 'resolution', '1k')]:
            with self.subTest(model=model):
                self.item.model, self.item.resolution = model, '1K'
                self.item.reference_images = ['data:image/png;base64,' + base64.b64encode(png()).decode()] * 2
                self.deps.higgsfield_upload = Mock(side_effect=['first', 'second'])
                self.deps.higgsfield_submit = Mock(return_value='submitted')
                self.deps.higgsfield_await = Mock(return_value={'status':'succeeded','url':'https://fixture'})
                self.deps.fetcher = Mock(return_value=png())
                callback = Mock()
                self.execute(on_task=callback)
                self.assertEqual(self.deps.higgsfield_upload.call_count, count)
                self.assertEqual(self.deps.higgsfield_submit.call_args.args[0][field], value)
                self.assertEqual(self.deps.higgsfield_submit.call_args.args[0]['mediaIds'], ['first', 'second'][:count])
                callback.assert_called_once_with('submitted')

    def test_kling_single_prepared_reference_and_supported_ratio(self):
        self.kling()
        self.deps.kling_build.return_value['reference'] = {'mimeType':'image/png','data':'original'}
        self.deps.kling_prepare = Mock(return_value={'mimeType':'image/jpeg','data':'prepared'})
        self.deps.fetcher.return_value = png(size=(450,300))
        result = self.execute()
        self.assertEqual(result['aspect_ratio'], '3:2')
        self.assertEqual(self.deps.kling_submit.call_args.args[0]['references'], [{'mimeType':'image/jpeg','data':'prepared'}])

    def test_failed_receipt_does_not_poll_or_store(self):
        self.kling()
        callback = Mock(side_effect=RuntimeError('receipt transaction failed'))
        with self.assertRaisesMessage(RuntimeError, 'receipt transaction failed'):
            self.execute(on_task=callback)
        self.deps.kling_resolve.assert_not_called()
        self.assertFalse(any(key.startswith('generations/fixture/') for key in self.adapter.objects))

    def test_real_assembler_without_references_uses_original_prompt(self):
        from apps.generation.prompting.assembler import assemble_prompt
        self.deps.assemble = assemble_prompt
        self.execute()
        assembled = self.deps.gemini_generate.call_args.args[0]['assembled']
        self.assertIn('Original prompt', assembled['instruction'])
        self.assertEqual(assembled['groups'], [])

    def test_only_board_generations_ask_the_assembler_to_treat_references_as_context(self):
        self.execute()
        self.assertNotIn('referenceUse', self.deps.assemble.call_args.args[3])
        self.item.created_via = 'board'
        self.execute()
        self.assertEqual(self.deps.assemble.call_args.args[3], {'aspectRatio': '1:1', 'referenceUse': 'board'})


class NB3SessionExecutionTests(TestCase):
    setUp = ImageExecutionTests.setUp
    execute = ImageExecutionTests.execute
    stored = ImageExecutionTests.stored

    def session(self):
        self.item.model = 'Nano Banana 3'
        self.item.image_parent_id = None
        self.item.image_thread_id = 'thread'
        self.item.submission_input = {'interactionSession': True, 'generationOptions': {'thinkingLevel': 'HIGH'}}
        self.deps.interaction_create = Mock(return_value={'id': 'native-turn', 'created': '2026-12-14T12:00:00Z'})
        self.deps.interaction_retrieve = Mock(return_value={'status': 'completed', 'steps': [
            {'type': 'model_output', 'content': [{'type': 'image', 'mime_type': 'image/png', 'data': base64.b64encode(png()).decode()}]}]})

    def test_session_receipt_precedes_poll_and_preserves_master_bytes(self):
        self.session()
        events = []
        def receipt(task_id, **metadata):
            events.append(task_id)
            self.assertEqual(metadata['interaction_expires_at'], 1797854400000)
        def retrieve(*args, **kwargs):
            self.assertEqual(events, ['native-turn'])
            return {'status': 'completed', 'steps': [{'type': 'model_output', 'content': [
                {'type': 'image', 'mime_type': 'image/png', 'data': base64.b64encode(png()).decode()}]}]}
        self.deps.interaction_retrieve.side_effect = retrieve
        self.assertEqual(self.execute(on_task=receipt)['status'], 'succeeded')
        self.deps.interaction_create.assert_called_once()
        self.deps.gemini_generate.assert_not_called()
        self.assertEqual(self.stored(), png())

    def test_completed_session_records_its_measured_retrieval_size(self):
        self.session()
        self.item.task_id = 'accepted'
        self.deps.interaction_retrieve.return_value = {**self.deps.interaction_retrieve.return_value, 'responseBytes': 178_000_000}
        self.assertEqual(self.execute()['provider_usage'], {'interactionBytes': 178_000_000})

    def test_resuming_accepted_interaction_never_submits_or_reassembles_references(self):
        self.session()
        self.item.task_id = 'already-accepted'
        self.assertEqual(self.execute()['status'], 'succeeded')
        self.deps.interaction_create.assert_not_called()
        self.deps.assemble.assert_not_called()
        self.deps.interaction_retrieve.assert_called_once_with('already-accepted', signal=self.signal, env={})

    def test_followup_chains_or_sends_the_parent_image_as_admitted(self):
        self.session()
        self.item.image_parent_id = 'parent'
        url = self.storage.upload_buffer(png(), 'generations/parent/chosen.png', 'png')
        parent = SimpleNamespace(task_id='parent-turn', url=url, submission_input={'interactionSession': True})
        payloads = []
        for admitted in ({'interactionSession': True}, {'interactionSession': True, 'threadSeed': True},
                         {'interactionSession': False, 'threadSeed': True}):
            self.item.submission_input = {**admitted, 'threadParentId': 'parent', 'generationOptions': {}}
            self.deps.interaction_create.reset_mock()
            self.deps.gemini_generate.reset_mock()
            with patch('apps.generation.services.image_threads.parent_for_execution', return_value=parent):
                self.assertEqual(self.execute(on_task=lambda *args, **kwargs: None)['status'], 'succeeded')
            sent = self.deps.interaction_create if admitted['interactionSession'] else self.deps.gemini_generate
            sent.assert_called_once()
            payloads.append(sent.call_args.args[0])
        self.deps.assemble.assert_not_called()
        self.assertEqual((payloads[0]['previousInteractionId'], payloads[0]['mediaParts']), ('parent-turn', []))
        for payload in payloads[1:]:
            self.assertNotIn('previousInteractionId', payload)
            self.assertEqual(base64.b64decode(payload['mediaParts'][0]['inlineData']['data']), png())
            self.assertEqual(payload['assembled'], {'groups': [], 'instruction': 'Original prompt'})

    def test_direct_upscale_stays_single_turn(self):
        self.session()
        self.item.submission_input = {'task': 'UPSCALE'}
        self.item.reference_images = [self.storage.upload_buffer(png(), 'generations/source/source.png', 'png')]
        self.assertEqual(self.execute()['status'], 'succeeded')
        self.deps.interaction_create.assert_not_called()
        self.assertEqual(self.deps.gemini_generate.call_args.args[0]['task'], 'UPSCALE')

    def test_running_interaction_defers_and_cancelled_interaction_settles(self):
        self.session()
        self.item.task_id = 'accepted'
        self.deps.interaction_retrieve.return_value = {'status': 'in_progress'}
        with self.assertRaises(ProviderError) as error:
            self.execute()
        self.assertEqual(error.exception.code, 'task_pending')
        self.deps.interaction_retrieve.return_value = {'status': 'cancelled'}
        self.assertEqual(self.execute()['status'], 'cancelled')
        self.deps.interaction_create.assert_not_called()
