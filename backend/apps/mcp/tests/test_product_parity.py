"""Product capabilities through the authenticated MCP protocol, with local synthetic media only."""
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.generation.models import Generation
from apps.generation.model_registry import model_definition
from apps.generation.services import submission
from apps.mcp import catalog, results
from apps.mcp.registry import REGISTRY
from apps.mcp_auth.principal import authenticate_bearer
from apps.projects.models import Project
from .support import ERAS, McpCase
from .test_paid_tools import mid_minute
from .test_results import StorageMixin, granted_key, png_bytes


@override_settings(VEEVEE_OPENAI_IMAGE=True)
class ProductParityTests(StorageMixin, McpCase):
    def setUp(self):
        super().setUp()
        self.use_storage()
        self.raw = self.token(scopes=('veevee.read', 'veevee.generate', 'veevee.organize'), auto_approve=100)
        clock = patch('apps.mcp_auth.controls.now_ms', return_value=mid_minute())
        clock.start()
        self.addCleanup(clock.stop)
        self.source = Generation.objects.create(
            id=uuid.uuid4(), kind='image', status='succeeded', model='Nano Banana 3', prompt='synthetic source',
            url=self.store('generations/source.png', png_bytes(), 'image/png'),
            user_id=self.user.id, created_at=1, updated_at=1)

    def start(self, tool, arguments, era='legacy'):
        arguments = {'wait': False, **arguments}
        estimate = self.call(self.raw, 'estimate_cost', {'tool': tool, 'arguments': arguments}, era)
        self.assertFalse(estimate.is_error, estimate.content)
        result = self.call(self.raw, tool, {**arguments, 'quoteToken': estimate.structured_content['token'],
                                           'confirmedByUser': True}, era)
        self.assert_structured(result, results.RESULT_SCHEMA)
        return result, Generation.objects.get(pk=result.structured_content['generation']['id'])

    def test_direct_upscale_quotes_submits_and_replays_with_agent_admission(self):
        for era in ERAS:
            with self.subTest(era=era):
                arguments = {'model': 'nano-banana-3', 'sourceId': str(self.source.id),
                             'params': {'resolution': '8K'}, 'idempotencyKey': f'direct-upscale-{era}'}
                result, row = self.start('upscale_media', arguments, era)
                self.assertEqual((row.kind, row.model, row.resolution, row.created_via),
                                 ('image', 'Nano Banana 3', '8K', 'mcp'))
                self.assertEqual(row.submission_input['task'], 'UPSCALE')
                self.assertEqual(row.submission_input['sourceGenerationId'], str(self.source.id))
                self.assertEqual(row.mcp_token_id, authenticate_bearer(self.raw).token_id)
                self.assertEqual(result.structured_content['generation']['related']['upscaleSourceId'], str(self.source.id))
                again, replay = self.start('upscale_media', arguments, era)
                self.assertEqual(row.id, replay.id)
                self.assertEqual(again.structured_content['generation']['cost']['bookedCents'], row.price_cents)
                row.status = 'succeeded'
                row.save(update_fields=['status'])
        poor = self.token(cap=1)
        refused = self.call(poor, 'upscale_media', {'model': 'nano-banana-3', 'sourceId': str(self.source.id),
                                                 'params': {'resolution': '2K'}, 'wait': False})
        self.assert_tool_error(refused, 'BUDGET_EXCEEDED')

    def test_image_controls_round_trip_through_quote_submission_and_reads(self):
        for era in ERAS:
            for model, controls in (
                ('gpt-image-2-5-sunburst', {'imageQuality': 'low', 'imageBackground': 'transparent'}),
                ('seedream-5-5', {'imageBackground': 'transparent'}),
                ('seedream-5-5', {'layers': {'maxImages': 3, 'textRecognition': True}}),
                ('nano-banana-3', {'layers': {'maxImages': 4, 'textRecognition': False}}),
                ('nano-banana-3', {'task': 'SVG_LAYERING'}),
                ('nano-banana-3', {'baseImageId': str(self.source.id), 'maskImageId': str(self.source.id)}),
            ):
                with self.subTest(era=era, model=model, controls=controls):
                    arguments = {'model': model, 'prompt': 'synthetic image', **controls}
                    if 'layers' in controls:
                        arguments['referenceIds'] = [str(self.source.id)]
                    _, row = self.start('generate_image', arguments, era)
                    read = self.call(self.raw, 'get_generation', {'id': str(row.id), 'wait': False}, era)
                    self.assert_structured(read, results.RESULT_SCHEMA)
                    params = read.structured_content['generation']['params']
                    for key in ('imageQuality', 'imageBackground', 'layers'):
                        if key in controls:
                            self.assertEqual(params[key], controls[key])
                    if 'task' in controls:
                        self.assertEqual(row.submission_input['task'], controls['task'])
                    if 'baseImageId' in controls:
                        self.assertEqual(set(row.submission_input['maskEdit']), {'baseImage', 'mask'})
                    row.status = 'succeeded'
                    row.save(update_fields=['status'])

    def test_mask_edit_of_a_4k_output_reaches_the_provider_within_the_masked_editing_limit(self):
        # Production 2026-12-15: an agent's NB3 mask edit of a 4K output (3136x1344) failed with HTTP 400
        # "Mask image (3136x1344) exceeds the maximum 2K size for masked editing".
        import base64
        import io
        from types import SimpleNamespace
        from unittest.mock import Mock
        from PIL import Image
        from apps.generation.providers import gemini
        from apps.generation.services.image_execution import Dependencies, execute_image
        from apps.generation.test_image_execution import Signal, png
        size = (3136, 1344)
        mask = Image.new('RGB', size, (0, 0, 0))
        mask.paste(Image.new('RGB', (800, 600), (255, 255, 255)), (100, 100))
        buffer = io.BytesIO()
        mask.save(buffer, format='PNG')
        images = {}
        for name, data in (('base', png_bytes(*size)), ('mask', buffer.getvalue())):
            images[name] = Generation.objects.create(
                id=uuid.uuid4(), kind='image', status='succeeded', model='Nano Banana 3', prompt=f'synthetic {name}',
                url=self.store(f'generations/{name}-4k.png', data, 'image/png'), user_id=self.user.id, created_at=1, updated_at=1)
        _, row = self.start('generate_image', {'model': 'nano-banana-3', 'prompt': 'Replace the masked area',
                                               'baseImageId': str(images['base'].id), 'maskImageId': str(images['mask'].id)})
        self.assertEqual(row.submission_input['generationOptions'], {'background': 'opaque'})
        deps = Dependencies()
        deps.assets, deps.pricing = [], []
        deps.assemble = Mock(return_value={'instruction': 'Replace the masked area', 'groups': []})
        deps.gemini_generate = Mock(return_value={'mimeType': 'image/png', 'base64': base64.b64encode(png()).decode()})
        execute_image(SimpleNamespace(**{field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}),
                      signal=Signal(), dependencies=deps, env={})
        payload = deps.gemini_generate.call_args.args[0]
        sent = {name: Image.open(io.BytesIO(base64.b64decode(payload['maskEdit'][name]['data']))) for name in ('baseImage', 'mask')}
        self.assertEqual(sent['baseImage'].size, sent['mask'].size)
        self.assertLessEqual(sent['baseImage'].width * sent['baseImage'].height, gemini.MASK_EDIT_MAX_PIXELS)

    def test_direct_upscale_rejects_unsupported_targets_without_creating_jobs(self):
        before = Generation.objects.count()
        for params in ({'resolution': '3K'}, {'resolution': '2K', 'scaleFactor': '4x'}):
            response = self.call(self.raw, 'estimate_cost', {'tool': 'upscale_media', 'arguments': {
                'model': 'nano-banana-3', 'sourceId': str(self.source.id), 'params': params}})
            self.assert_tool_error(response, 'INVALID_INPUT')
        self.assertEqual(Generation.objects.count(), before)

    def test_catalogue_exposes_registry_capabilities_and_model_specific_limits(self):
        response = self.call(self.raw, 'list_models')
        self.assertFalse(response.is_error, response.content)
        models = {model['id']: model for model in response.structured_content['models']}
        banana = models['nano-banana-3']['inputs']
        self.assertTrue(banana['maskEditing'])
        self.assertTrue(banana['svgLayering'])
        self.assertIn('image/svg+xml', models['nano-banana-3']['output']['mimeTypes'])
        self.assertEqual(banana['layerDecomposition'], model_definition('nano-banana-3')['capabilities']['layerDecomposition'])
        self.assertEqual(banana['upscale']['params']['resolution']['enum'], ['2K', '4K', '8K'])
        self.assertEqual(banana['layers']['maxImages']['default'], 4)
        self.assertNotIn('textRecognition', banana['layers'])
        self.assertIn('textRecognition', models['seedream-5-5']['inputs']['layers'])
        self.assertEqual(models['gpt-image-2-5-sunburst']['inputs']['imageSizes'], model_definition('gpt-image-2-5-sunburst')['capabilities']['imageSizes'])
        self.assertEqual(models['seedream-5-5']['inputs']['imageBackground']['enum'], ['opaque', 'transparent'])
        self.assertEqual(models['nano-banana-pro']['inputs']['maxReferenceImages'], 14)
        self.assertEqual(banana['imageBackground']['default'], 'auto')
        self.assertEqual(banana['multimodalReferences']['maxFiles'], 20)
        self.assertEqual(models['seedance-25']['output']['mimeTypes'], ['video/quicktime'])

    def test_seedance_4k_frame_adaptive_ratio_and_quote_match_web(self):
        arguments = {'model': 'seedance-25', 'prompt': 'A camera pans left', 'resolution': '4k',
                     'firstFrameId': str(self.source.id), 'wait': False}
        web = submission.quote_generation(self.user, 'video', {
            'model': 'Seedance 2.5', 'prompt': arguments['prompt'], 'resolution': '4k', 'firstFrame': self.source.url,
            'aspectRatio': 'adaptive', 'duration': 5, 'bitrateMode': 'high', 'generateAudio': True,
        })
        explicit = self.call(self.raw, 'estimate_cost', {'tool': 'generate_video',
                             'arguments': {**arguments, 'aspectRatio': 'adaptive'}})
        self.assertFalse(explicit.is_error, explicit.content)
        self.assertEqual(explicit.structured_content['costCents'], web['priceCents'])
        invalid = self.call(self.raw, 'estimate_cost', {'tool': 'generate_video',
                            'arguments': {**arguments, 'resolution': '1080p', 'aspectRatio': 'adaptive'}})
        self.assert_tool_error(invalid, 'INVALID_INPUT')
        result = self.call(self.raw, 'generate_video', {**arguments, 'quoteToken': explicit.structured_content['token'],
                                                       'confirmedByUser': True})
        self.assert_structured(result, results.RESULT_SCHEMA)
        row = Generation.objects.get(pk=result.structured_content['generation']['id'])
        self.assertEqual((row.aspect_ratio, row.resolution, row.bitrate_mode, row.price_cents),
                         ('adaptive', '4k', 'high', web['priceCents']))

    def test_layer_and_svg_downloads_preserve_bytes_and_composition_metadata(self):
        layer = png_bytes(12, 16)
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="12" height="16"/>'
        self.source.layers = [
            {'url': self.store('generations/source/layers/one.png', layer, 'image/png'), 'zIndex': 2,
             'boundingBox': {'x': 1, 'y': 2}, 'textRecognition': {'text': 'synthetic'}},
            {'url': self.store('generations/source/layers/editable.svg', svg, 'image/svg+xml'),
             'zIndex': 0, 'mimeType': 'image/svg+xml', 'label': 'Editable SVG'}]
        self.source.save(update_fields=['layers'])
        for era in ERAS:
            for tool, arguments in (
                ('get_generation', {'id': str(self.source.id), 'wait': False}),
                ('get_download_links', {'ids': [str(self.source.id)], 'variants': ['original']}),
            ):
                response = self.call(self.raw, tool, arguments, era)
                self.assertFalse(response.is_error, response.content)
                body = response.structured_content
                outputs = body['generation']['outputs'] if tool == 'get_generation' else body['items'][0]['outputs']
                self.assertEqual([output['role'] for output in outputs], ['primary', 'layer', 'svg'])
                self.assertEqual(outputs[1]['boundingBox'], {'x': 1, 'y': 2})
                self.assertEqual(outputs[1]['textRecognition'], {'text': 'synthetic'})
                self.assertEqual(outputs[2]['mimeType'], 'image/svg+xml')
                self.assertEqual(outputs[2]['zIndex'], 0)
                for output, original in zip(outputs[1:], (layer, svg)):
                    self.assertEqual(self.storage.read(granted_key(output['urls']['original'])), original)
                    self.assertIsNotNone(output['urlsExpireAt'])
            summary = self.call(self.raw, 'search_generations', {'text': 'synthetic source'}, era)
            self.assertEqual(len(summary.structured_content['items'][0]['outputs']), 1)

    def test_flagging_is_idempotent_scoped_and_visible_in_reads(self):
        for era in ERAS:
            arguments = {'id': str(self.source.id), 'flagged': True, 'reason': 'Review edge detail'}
            response = self.call(self.raw, 'set_flagged', arguments, era)
            self.assert_structured(response, REGISTRY['set_flagged'].output_schema)
            self.assertTrue(response.structured_content['changed'])
            self.assertTrue(response.structured_content['generation']['flagged'])
            self.assertEqual(response.structured_content['generation']['flagReason'], arguments['reason'])
            repeated = self.call(self.raw, 'set_flagged', arguments, era)
            self.assertFalse(repeated.structured_content['changed'])
            cleared = self.call(self.raw, 'set_flagged', {'id': str(self.source.id), 'flagged': False}, era)
            self.assertIsNone(cleared.structured_content['generation']['flagReason'])
        self.assert_tool_error(self.call(self.token(), 'set_flagged', arguments), 'INSUFFICIENT_SCOPE')
        self.assert_tool_error(self.call(self.raw, 'set_flagged', {**arguments, 'id': str(uuid.uuid4())}), 'NOT_FOUND')

    def test_project_details_are_read_only_and_visibility_filtered(self):
        visible = Project.objects.create(name='Visible', brief='Synthetic brief', created_at=1, updated_at=1)
        hidden = Project.objects.create(name='Private', access='admin', created_at=1, updated_at=1)
        for era in ERAS:
            response = self.call(self.raw, 'get_project', {'id': str(visible.id)}, era)
            self.assert_structured(response, REGISTRY['get_project'].output_schema)
            self.assertEqual(response.structured_content['project']['brief'], 'Synthetic brief')
            self.assert_tool_error(self.call(self.raw, 'get_project', {'id': str(hidden.id)}, era), 'NOT_FOUND')
        self.assertEqual(Project.objects.count(), 2)


class RegistrySchemaTests(SimpleTestCase):
    def test_reference_resolution_limits_are_advertised(self):
        from apps.generation.model_registry import MODEL_REGISTRY

        models = [model for model in MODEL_REGISTRY if model.get('capabilities', {}).get('referenceResolutions')]
        self.assertTrue(models)
        for model in models:
            self.assertEqual(catalog.inputs(model)['referenceResolutions'], model['capabilities']['referenceResolutions'])

    def test_agents_composer_accepts_direct_upscale_and_checks_registry_targets(self):
        from apps.agents import composer

        context = {'mode': 'upscale', 'model': 'nano-banana-3',
                   'upscale': {'media': 'image', 'params': {'resolution': '8K'}}}
        parsed = composer.parse(context)
        self.assertEqual((parsed['model'], parsed['params']), ('nano-banana-3', {'resolution': '8K'}))
        with self.assertRaises(composer.Invalid):
            composer.parse({**context, 'upscale': {'media': 'image', 'params': {'resolution': '3K'}}})

    def test_video_duration_and_upscale_scale_bounds_follow_registry(self):
        from apps.mcp.tools.generate import video_schema
        from apps.mcp.tools.finishing import upscale_params
        from apps.generation.model_registry import MODEL_REGISTRY
        from apps.mcp import errors

        model = {'id': 'test-video', 'kind': 'video', 'capabilities': {'durationRange': {'min': 3, 'max': 37}}}
        with patch('apps.mcp.tools.generate.models_of', return_value=[model]):
            properties = video_schema()['properties']
            duration = properties['durationSeconds']
            self.assertEqual((duration['minimum'], duration['maximum']), (3, 37))
            self.assertEqual(properties['mode']['enum'], ['generate'])
            self.assertEqual(properties['bitrateMode']['enum'], [])
        creative = next(model for model in MODEL_REGISTRY if model['id'] == 'magnific-creative')
        altered = {**creative, 'capabilities': {**creative['capabilities'], 'scaleFactors': ['2x']}}
        self.assertEqual(catalog.upscale_parameters(altered)['scaleFactor']['enum'], ['2x'])
        with self.assertRaises(errors.ToolError):
            upscale_params(altered, {'scaleFactor': '4x'})


class ResultDetailTests(StorageMixin, McpCase):
    """What the web's detail view shows beside the media reaches the agent: text, thoughts, grounding, extra images."""
    def setUp(self):
        super().setUp()
        self.use_storage()
        self.raw = self.token(scopes=('veevee.read',))
        extra = self.store('generations/answer/extra-1.png', png_bytes(20, 10), 'image/png')
        self.row = Generation.objects.create(
            id=uuid.uuid4(), kind='image', status='succeeded', model='Nano Banana 3', prompt='synthetic grounded answer',
            url=self.store('generations/answer.png', png_bytes(), 'image/png'), user_id=self.user.id, created_at=1, updated_at=1,
            submission_input={'task': 'SVG_LAYERING', 'imageGenerationOptions': {'format': 'png'}},
            provider_usage={'generatedText': 'Here is the answer.', 'thoughtSummaries': ['Considered framing.'],
                            'groundingSources': [{'uri': 'https://example.org/a', 'title': 'A'}],
                            'searchEntryPoint': '<div>Search</div>',
                            'additionalImages': [{'url': extra, 'width': 20, 'height': 10}]})

    def test_get_generation_returns_details_additional_outputs_and_param_echoes(self):
        for era in ERAS:
            with self.subTest(era=era):
                response = self.call(self.raw, 'get_generation', {'id': str(self.row.id), 'wait': False}, era)
                self.assert_structured(response, results.RESULT_SCHEMA)
                generation = response.structured_content['generation']
                self.assertEqual(generation['details'], {
                    'text': 'Here is the answer.', 'thoughtSummaries': ['Considered framing.'],
                    'groundingSources': [{'uri': 'https://example.org/a', 'title': 'A'}], 'searchEntryPoint': '<div>Search</div>'})
                self.assertEqual([output['role'] for output in generation['outputs']], ['primary', 'additional'])
                extra = generation['outputs'][1]
                self.assertEqual(extra['mimeType'], 'image/png')
                self.assertEqual(self.storage.read(granted_key(extra['urls']['original'])), png_bytes(20, 10))
                self.assertEqual(generation['params']['task'], 'SVG_LAYERING')
                self.assertEqual(generation['params']['maskEdited'], False)

    def test_download_links_include_additional_images_and_summaries_stay_small(self):
        links = self.call(self.raw, 'get_download_links', {'ids': [str(self.row.id)], 'variants': ['original']})
        self.assertFalse(links.is_error, links.content)
        self.assertEqual([o['role'] for o in links.structured_content['items'][0]['outputs']], ['primary', 'additional'])
        summary = self.call(self.raw, 'search_generations', {'text': 'synthetic grounded'})
        item = summary.structured_content['items'][0]
        self.assertEqual(len(item['outputs']), 1)
        self.assertNotIn('details', item)

    def test_a_row_without_details_has_none(self):
        plain = Generation.objects.create(id=uuid.uuid4(), kind='image', status='succeeded', model='Nano Banana 3', prompt='plain',
                                          url=self.store('generations/plain.png', png_bytes(), 'image/png'),
                                          user_id=self.user.id, created_at=2, updated_at=2)
        found = self.call(self.raw, 'get_generation', {'id': str(plain.id), 'wait': False})
        self.assertNotIn('details', found.structured_content['generation'])
        self.assertEqual(len(found.structured_content['generation']['outputs']), 1)
