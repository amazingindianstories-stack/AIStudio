"""The catalogue must keep up with the model registry: a registry capability with no MCP mapping fails here."""
from django.test import SimpleTestCase

from apps.generation.model_registry import MODEL_REGISTRY
from apps.mcp import catalog

PRICED = 'priced'      # changes the price only; estimate_cost and the paid tools price it through the shared quote
POLICY = 'policy'      # an operator or executor policy, not an artist input
# Registry capability -> the list_models inputs key(s) that advertise it (one of them must be present), or PRICED/POLICY.
CAPABILITY_MAP = {
    'aspectRatios': ('aspectRatio',), 'resolutions': ('resolution',), 'seed': ('seed',),
    'audio': ('generateAudio', 'maxReferenceAudios'), 'backgrounds': ('imageBackground',),
    'bitrate': ('bitrateMode',), 'draft': ('draft',), 'durationRange': ('durationSeconds',),
    'durations': ('durationSeconds',), 'editExtend': ('mode',), 'inputDrivenVideo': ('durationSeconds',),
    'experimentalAbovePixels': ('experimentalAbovePixels',), 'imageSizes': ('imageSizes',),
    'referenceResolutions': ('referenceResolutions',), 'qualities': ('imageQuality',),
    'firstLastFrame': ('firstLastFrame',), 'firstFrameContinuation': ('firstLastFrame',),
    'generationControls': ('imageGenerationOptions',), 'multimodalImageInputs': ('documentReferences',),
    'layerDecomposition': ('layers', 'layerDecomposition'), 'maskEditing': ('maskEditing',),
    'svgLayering': ('svgLayering',), 'upscaleResolutions': ('upscale',), 'imageThread': ('imageThread',),
    'maxReferenceAudios': ('maxReferenceAudios',), 'maxReferenceImages': ('maxReferenceImages',),
    'maxReferenceVideos': ('maxReferenceVideos',), 'videoReference': ('maxReferenceVideos',),
    'referenceAudioSeconds': ('referenceAudioSeconds',), 'referenceVideoSeconds': ('referenceVideoSeconds',),
    'scaleFactors': ('params',), 'upscaleMedia': ('media',),
    'imagePriceScalesWithResolution': PRICED, 'qualityPriceFactors': PRICED, 'resolutionPriceFactors': PRICED,
    'videoBestOf': POLICY,
}
# generationControls keys: all are fields of imageGenerationOptions (its schema is built from this same registry entry).
FIELD = 'imageGenerationOptions'


class CatalogueParityTests(SimpleTestCase):
    def test_every_registry_capability_has_an_mcp_mapping(self):
        keys = {key for model in MODEL_REGISTRY for key in model.get('capabilities', {})}
        self.assertEqual(sorted(keys - set(CAPABILITY_MAP)), [],
                         'A registry capability has no MCP mapping: expose it in catalog.inputs and add it to CAPABILITY_MAP.')
        self.assertEqual(sorted(set(CAPABILITY_MAP) - keys), [], 'CAPABILITY_MAP names a capability the registry no longer has.')

    def test_every_offered_registry_model_has_a_tool(self):
        from apps.mcp.registry import REGISTRY
        from apps.workers.depth_submission import MODEL as DEPTH_MODEL

        for model in MODEL_REGISTRY:
            if model['offered']:
                tool = 'generate_depth' if model['name'] == DEPTH_MODEL else catalog.TOOLS.get(model['kind'])
                self.assertIn(tool, REGISTRY, model['id'])

    def test_each_mapped_capability_is_advertised_by_the_models_that_have_it(self):
        for model in MODEL_REGISTRY:
            if not model.get('offered', True):
                continue
            advertised = catalog.inputs(model)
            for key, target in ((k, CAPABILITY_MAP[k]) for k in model.get('capabilities', {})):
                if target in (PRICED, POLICY):
                    continue
                if model['kind'] == 'upscale' and key in ('aspectRatios', 'resolutions'):
                    continue        # upscale models take their settings in inputs.params, not the generate inputs
                with self.subTest(model=model['id'], capability=key):
                    self.assertTrue(any(name in advertised for name in target), f'{model["id"]}: {key} is not in list_models inputs')

    def test_every_generation_control_is_passed_through_to_the_agent(self):
        from apps.mcp.tools.generate import generation_options_schema

        for model in MODEL_REGISTRY:
            controls = model.get('capabilities', {}).get('generationControls')
            if controls and model.get('offered', True):
                self.assertEqual(catalog.inputs(model)[FIELD], controls)
                self.assertEqual(set(generation_options_schema([model])['properties']), set(controls))

    def test_png_is_advertised_as_the_default_for_models_with_a_format_control(self):
        for model in (m for m in MODEL_REGISTRY if m['kind'] in ('image', 'video', 'upscale')):
            output = catalog.output_of(model)
            has_format = 'format' in (model.get('capabilities', {}).get('generationControls') or {})
            if has_format:
                self.assertEqual(output.get('defaultMimeType'), 'image/png', model['id'])
                self.assertIn('image/png', output['mimeTypes'])
