"""Every registered MCP tool must build its input schema; a bad helper call there breaks tool listing for all clients."""
from django.test import SimpleTestCase
from jsonschema import Draft202012Validator

from apps.mcp.registry import REGISTRY
from apps.mcp.tools import generate  # noqa: F401  (registers the tools)


class ToolSchemaTests(SimpleTestCase):
    def test_every_tool_input_schema_builds(self):
        self.assertTrue(REGISTRY)
        for name, spec in REGISTRY.items():
            with self.subTest(tool=name):
                self.assertEqual(spec.schema()['type'], 'object')
                Draft202012Validator.check_schema(spec.schema())
                spec.definition()

    def test_image_layers_property_keeps_its_description(self):
        layers = REGISTRY['generate_image'].schema()['properties']['layers']
        self.assertEqual(layers['type'], 'object')
        self.assertIn('maxImages', layers['properties'])
        self.assertIn('layerDecomposition', layers['description'])

    def test_image_mask_inputs_are_advertised_with_the_masked_editing_size(self):
        properties = REGISTRY['generate_image'].schema()['properties']
        for name in ('baseImageId', 'maskImageId'):
            self.assertEqual(properties[name]['type'], 'string')
            self.assertIn('pattern', properties[name])
        self.assertIn('maskEditing', properties['baseImageId']['description'])
        self.assertIn('4,194,304 pixels', properties['baseImageId']['description'])
