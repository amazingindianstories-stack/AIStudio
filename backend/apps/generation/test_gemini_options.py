"""Executable request/response contracts for documented Nano Banana 3 controls, without live providers."""
import json
import unittest
from apps.integrations.transport import HttpResult
from apps.generation.model_registry import capability
from apps.generation.providers import gemini
from apps.generation.providers.gemini_options import options_for, grounding_sources, grounding_supports, search_entry_point
from apps.generation.services.pricing import compute_cost

MODEL = 'Nano Banana 3'


class GeminiOptionsTests(unittest.TestCase):
    def payload(self, **body):
        options = options_for(MODEL, body)
        return gemini.build_payload({'modelDisplay': MODEL, 'assembled': {'groups': [], 'instruction': 'A teapot'},
                                     'options': options, 'imageSize': body.get('resolution', '1K')},
                                    env={'GOOGLE_GENAI_BACKEND': 'vertex'})

    def test_custom_dimensions_replace_aspect_and_preserve_png_alpha(self):
        payload = self.payload(imageBackground='transparent', imageGenerationOptions={'dimensions': {'width': 1920, 'height': 1080}})
        image = payload['generationConfig']['imageConfig']
        self.assertEqual(image, {'imageSize': '1920x1080', 'background': 'TRANSPARENT',
                                 'imageOutputOptions': {'mimeType': 'image/png'}})

    def test_thinking_and_independent_search_types(self):
        for value, expected in [('web', ['webSearch']), ('image', ['imageSearch']), ('webAndImage', ['webSearch', 'imageSearch'])]:
            with self.subTest(value=value):
                payload = self.payload(imageGenerationOptions={'thinkingLevel': 'HIGH', 'search': value})
                self.assertEqual(payload['generationConfig']['thinkingConfig'], {'thinkingLevel': 'HIGH'})
                self.assertEqual(set(payload['tools'][0]['googleSearch']['searchTypes']), set(expected))

    def test_default_payload_has_no_new_controls(self):
        self.assertEqual(self.payload()['generationConfig'], {'responseModalities': ['TEXT', 'IMAGE'],
            'imageConfig': {'aspectRatio': '1:1', 'imageSize': '1K', 'imageOutputOptions': {'mimeType': 'image/png'}}})
        old = gemini.build_payload({'modelDisplay': 'Nano Banana Pro', 'assembled': {'groups': [], 'instruction': 'A teapot'}})
        self.assertNotIn('tools', old)
        self.assertNotIn('thinkingConfig', old['generationConfig'])

    def test_invalid_options_fail_before_provider_request(self):
        cases = [{'dimensions': {'width': 1, 'height': 1}}, {'dimensions': {'width': True, 'height': 1024}},
                 {'dimensions': {'width': 256, 'height': 8192}}, {'thinkingLevel': 'low'}, {'search': True},
                 {'format': 'gif'}, {'compressionQuality': 90}, {'arbitrary': True}]
        for options in cases:
            with self.subTest(options=options), self.assertRaises(ValueError):
                options_for(MODEL, {'imageGenerationOptions': options})
        with self.assertRaises(ValueError):
            options_for(MODEL, {'imageBackground': 'transparent', 'imageGenerationOptions': {'format': 'jpeg'}})
        with self.assertRaises(ValueError):
            options_for('Nano Banana Pro', {'imageGenerationOptions': {'thinkingLevel': 'HIGH'}})

    def test_system_instruction_youtube_and_response_controls(self):
        payload = self.payload(imageGenerationOptions={'youtubeUrl': 'https://youtu.be/abcdefghijk',
            'systemInstruction': 'Use a restrained editorial style.', 'maxOutputTokens': 32768.0,
            'includeThoughts': True, 'responseMode': 'image'})
        self.assertEqual(payload['contents'][0]['parts'][0]['fileData']['fileUri'], 'https://www.youtube.com/watch?v=abcdefghijk')
        self.assertEqual(payload['systemInstruction']['parts'][0]['text'], 'Use a restrained editorial style.')
        self.assertEqual(payload['generationConfig']['maxOutputTokens'], 32768)
        self.assertEqual(payload['generationConfig']['responseModalities'], ['IMAGE'])
        self.assertEqual(payload['generationConfig']['thinkingConfig'], {'includeThoughts': True})
        with self.assertRaises(ValueError):
            self.payload(imageGenerationOptions={'youtubeUrl': 'https://attacker.invalid/watch?v=abcdefghijk'})

    def test_documented_people_media_and_jpeg_controls(self):
        payload = self.payload(imageGenerationOptions={'format': 'jpeg', 'compressionQuality': 91.0,
            'personGeneration': 'ALLOW_ADULT', 'prominentPeople': 'BLOCK_PROMINENT_PEOPLE',
            'mediaResolution': 'MEDIA_RESOLUTION_ULTRA_HIGH'})
        config = payload['generationConfig']
        self.assertEqual(config['mediaResolution'], 'MEDIA_RESOLUTION_ULTRA_HIGH')
        self.assertEqual(config['imageConfig']['personGeneration'], 'ALLOW_ADULT')
        self.assertEqual(config['imageConfig']['prominentPeople'], 'BLOCK_PROMINENT_PEOPLE')
        self.assertEqual(config['imageConfig']['imageOutputOptions'], {'mimeType': 'image/jpeg', 'compressionQuality': 91})

    def test_png_is_the_default_output_format(self):
        output = lambda **body: self.payload(**body)['generationConfig']['imageConfig'].get('imageOutputOptions')
        self.assertEqual(output(), {'mimeType': 'image/png'})
        self.assertEqual(output(imageGenerationOptions={'thinkingLevel': 'HIGH'}), {'mimeType': 'image/png'})
        self.assertEqual(output(imageGenerationOptions={'format': 'png'}), {'mimeType': 'image/png'})
        self.assertEqual(output(imageBackground='transparent'), {'mimeType': 'image/png'})
        self.assertEqual(output(imageGenerationOptions={'format': 'jpeg'}), {'mimeType': 'image/jpeg'})
        self.assertIsNone(output(imageGenerationOptions={'format': 'auto'}))

    def test_png_default_leaves_other_gemini_models_and_tasks_alone(self):
        image = {'mimeType': 'image/png', 'data': 'x'}
        base = {'assembled': {'groups': [{'tag': '@img1', 'header': 'REFERENCE @img1', 'images': [image], 'identity': False, 'tiles': []}],
                              'instruction': 'A teapot'}, 'options': {}}
        env = {'GOOGLE_GENAI_BACKEND': 'vertex'}
        for task in ('UPSCALE', 'SVG_LAYERING'):
            config = gemini.build_payload({**base, 'modelDisplay': MODEL, 'task': task}, env=env)['generationConfig']
            self.assertNotIn('imageOutputOptions', config['imageConfig'])
        other = next(name for name in ('Nano Banana Pro', 'Nano Banana 2.1')
                     if not capability(name, 'generationControls', None))
        config = gemini.build_payload({**base, 'modelDisplay': other}, env=env)['generationConfig']
        self.assertNotIn('imageOutputOptions', config['imageConfig'])

    def test_grounding_supports_keep_safe_chunk_indices(self):
        candidate = {'groundingMetadata': {'groundingChunks': [{'web': {'uri': 'javascript:alert(1)'}},
            {'image': {'sourceUri': 'https://example.org/page'}}],
            'groundingSupports': [{'segment': {'text': 'A brass teapot'}, 'groundingChunkIndices': [0, 1, 9]}]}}
        self.assertEqual(grounding_supports(candidate), [{'text': 'A brass teapot', 'sourceIndices': [1]}])
        self.assertEqual(grounding_sources(candidate)[0]['chunkIndex'], 1)

    def test_options_roundtrip(self):
        options = options_for(MODEL, {'imageGenerationOptions': {'format': 'png'}, 'imageBackground': 'transparent'})
        self.assertEqual(options_for(MODEL, {'imageGenerationOptions': options}), options)

    def test_8k_uses_stream_endpoint_and_collects_final_image(self):
        env = {'GOOGLE_GENAI_BACKEND': 'vertex', 'GCP_PROJECT_ID': 'disposable-project'}
        self.assertTrue(gemini.endpoint(MODEL, env, streaming=True).endswith(':streamGenerateContent'))
        merged = gemini.merge_stream([{'candidates': [{'content': {'parts': [{'thought': True, 'inlineData': {'data': 'draft'}}]}}]},
            {'candidates': [{'content': {'parts': [{'inlineData': {'data': 'final', 'mimeType': 'image/png'}}]}, 'finishReason': 'STOP'}],
             'usageMetadata': {'candidatesTokenCount': 11340}}])
        self.assertEqual(gemini.final_image(merged['candidates'][0]['content']['parts'])['data'], 'final')
        self.assertEqual(merged['usageMetadata']['candidatesTokenCount'], 11340)

    def test_source_attribution_uses_containing_page_and_filters_unsafe_links(self):
        sources = grounding_sources({'groundingMetadata': {'groundingChunks': [
            {'image': {'sourceUri': 'https://example.org/page', 'imageUri': 'https://example.org/photo.png', 'title': 'Source'}},
            {'web': {'uri': 'javascript:alert(1)'}}, {'web': {'uri': 'https://user:secret@example.org/'}},
            {'web': {'uri': 'https://example.net/article'}}]}})
        self.assertEqual([source['url'] for source in sources], ['https://example.org/page', 'https://example.net/article'])

    def test_pricing_custom_tiers_and_8k(self):
        pricing = [{'model': MODEL, 'unit': 'per_image', 'unitCostCents': 4}]
        for resolution, expected in [('1K', 4), ('2K', 6), ('4K', 12), ('8K', 35)]:
            self.assertEqual(compute_cost({'model': MODEL, 'resolution': resolution}, pricing), expected)
        self.assertEqual(compute_cost({'model': MODEL, 'resolution': '8K', 'submissionInput': {'generationOptions': {
            'dimensions': {'width': 1024, 'height': 1024}}}}, pricing), 4)
        self.assertEqual(compute_cost({'model': MODEL, 'submissionInput': {'generationOptions': {
            'dimensions': {'width': 1920, 'height': 1080}}}}, pricing), 6)

    def test_search_and_other_controls_price_from_pricing_rows_in_estimator_cents(self):
        pricing = [{'model': MODEL, 'unit': 'per_image', 'unitCostCents': 4},
                   {'model': MODEL + ' · search', 'unit': 'per_1000_requests', 'unitCostCents': 3000}]
        def cost(**options):
            return compute_cost({'model': MODEL, 'resolution': '4K', 'submissionInput': {'generationOptions': options}}, pricing)
        self.assertEqual(cost(), 12)
        self.assertEqual(cost(background='transparent', thinkingLevel='HIGH'), 12)
        self.assertEqual(cost(search='web'), 15)
        self.assertEqual(cost(search='webAndImage'), 18)
        self.assertEqual(cost(search='off'), 12)
        self.assertEqual(compute_cost({'model': MODEL, 'resolution': '4K', 'submissionInput': {'generationOptions': {'search': 'web'}}},
                                      pricing[:1]), 12)

    def test_search_entry_point_keeps_only_provider_markup_text(self):
        self.assertEqual(search_entry_point({'groundingMetadata': {'searchEntryPoint': {'renderedContent': '<div>chips</div>'}}}),
                         '<div>chips</div>')
        for metadata in ({}, {'searchEntryPoint': {}}, {'searchEntryPoint': {'renderedContent': ''}},
                         {'searchEntryPoint': {'renderedContent': ['x']}}):
            self.assertIsNone(search_entry_point({'groundingMetadata': metadata}))

    def test_text_and_grounding_return_only_when_an_option_needs_them(self):
        response = {'candidates': [{'content': {'parts': [{'text': 'Here is your teapot.'}, {'thought': True, 'text': 'Plan'},
            {'inlineData': {'data': 'master', 'mimeType': 'image/png'}}]},
            'groundingMetadata': {'searchEntryPoint': {'renderedContent': '<div>chips</div>'},
                                  'groundingChunks': [{'web': {'uri': 'https://example.org/page'}}]}}]}

        class Transport:
            def request(self, method, url, **kwargs):
                return HttpResult(200, json.dumps(response).encode())

        def generate(**options):
            return gemini.generate_image({'modelDisplay': MODEL, 'assembled': {'groups': [], 'instruction': 'A teapot'},
                                          'imageSize': '1K', 'options': options_for(MODEL, {'imageGenerationOptions': options})},
                                         env={'GOOGLE_API_KEY': 'fixture'}, transport=Transport())
        image_only = {'base64', 'mimeType', 'responseBytes'}
        self.assertEqual(set(generate(background='auto')), image_only)
        self.assertEqual(set(generate(background='transparent', thinkingLevel='HIGH')), image_only)
        self.assertEqual(generate(responseMode='textAndImage')['text'], 'Here is your teapot.')
        self.assertEqual(generate(includeThoughts=True)['thoughtSummaries'], ['Plan'])
        grounded = generate(search='web')
        self.assertEqual((grounded['searchEntryPoint'], grounded['groundingSources'][0]['url']), ('<div>chips</div>', 'https://example.org/page'))
