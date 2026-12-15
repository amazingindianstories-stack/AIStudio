"""Nano Banana 3 hard mask edits stay within Vertex's masked-editing size. Mock providers only.

Production (2026-12-14/15): every mask edit on a 4K or larger Nano Banana 3 output failed with HTTP 400
"Mask image (3136x1344) exceeds the maximum 2K size for masked editing", from the composer and from MCP alike.
"""
import base64
import io
from types import SimpleNamespace
from unittest.mock import Mock

from django.test import SimpleTestCase
from PIL import Image

from apps.media.storage import MemoryAdapter, StorageService
from .providers import gemini
from .services.image_execution import Dependencies, execute_image
from .test_image_execution import Signal, png

LIMIT = gemini.MASK_EDIT_MAX_PIXELS


def encoded(image, format='PNG'):
    buffer = io.BytesIO()
    image.save(buffer, format=format)
    return {'mimeType': 'image/' + format.lower(), 'data': base64.b64encode(buffer.getvalue()).decode()}


def mask_of(size, box):
    """A painted-mask PNG as the composer exports it: opaque black, white where the edit goes."""
    image = Image.new('RGBA', size, (0, 0, 0, 255))
    image.paste(Image.new('RGBA', (box[2] - box[0], box[3] - box[1]), (255, 255, 255, 255)), box[:2])
    return encoded(image)


def opened(media):
    return Image.open(io.BytesIO(base64.b64decode(media['data'])))


class FitMaskEditTests(SimpleTestCase):
    def test_bases_within_the_limit_are_sent_as_stored(self):
        for size, format in (((1024, 1024), 'JPEG'), ((2048, 2048), 'PNG'), ((2720, 1530), 'WEBP')):
            with self.subTest(size=size, format=format):
                base, mask = encoded(Image.new('RGB', size, (10, 20, 30)), format), mask_of(size, (0, 0, 100, 100))
                sent = gemini.fit_mask_edit(base, mask)
                self.assertIs(sent[0], base)
                self.assertIs(sent[1], mask)

    def test_an_exif_rotated_base_is_sent_upright(self):
        exif = Image.Exif()
        exif[0x0112] = 6     # stored landscape, displayed portrait
        buffer = io.BytesIO()
        Image.new('RGB', (800, 600), (10, 20, 30)).save(buffer, format='JPEG', exif=exif)
        base = {'mimeType': 'image/jpeg', 'data': base64.b64encode(buffer.getvalue()).decode()}
        sent, mask = gemini.fit_mask_edit(base, mask_of((600, 800), (0, 0, 64, 64)))
        self.assertEqual((sent['mimeType'], opened(sent).size, opened(mask).size), ('image/png', (600, 800), (600, 800)))

    def test_larger_bases_and_their_masks_are_scaled_to_the_limit_at_the_base_aspect_ratio(self):
        # The exact sizes production sent: a 4K 21:9 output, an 8K 21:9 output and a 3:4 base just over the limit.
        for size in ((3136, 1344), (6122, 2624), (1776, 2368)):
            with self.subTest(size=size):
                box = (size[0] // 4, size[1] // 4, size[0] // 2, size[1] // 2)
                base, mask = gemini.fit_mask_edit(encoded(Image.new('RGB', size, (10, 20, 30))), mask_of(size, box))
                base_image, mask_image = opened(base), opened(mask)
                width, height = base_image.size
                self.assertLessEqual(width * height, LIMIT)
                self.assertGreater(width * height, LIMIT * 0.99)
                self.assertAlmostEqual(width / height, size[0] / size[1], delta=0.002)
                self.assertEqual((base['mimeType'], base_image.format), ('image/png', 'PNG'))
                self.assertEqual((mask['mimeType'], mask_image.format, mask_image.size), ('image/png', 'PNG', (width, height)))
                self.assertEqual({color for _, color in mask_image.convert('RGB').getcolors(4)}, {(0, 0, 0), (255, 255, 255)})
                scale = width / size[0]
                inside = (round((box[0] + box[2]) / 2 * scale), round((box[1] + box[3]) / 2 * scale))
                self.assertEqual(mask_image.convert('RGB').getpixel(inside), (255, 255, 255))
                self.assertEqual(mask_image.convert('RGB').getpixel((width - 1, height - 1)), (0, 0, 0))

    def test_a_mask_of_another_size_is_scaled_to_the_base(self):
        base = encoded(Image.new('RGB', (1024, 512), (10, 20, 30)))
        sent_base, mask = gemini.fit_mask_edit(base, mask_of((2048, 1024), (0, 0, 1024, 1024)))
        self.assertEqual(sent_base, base)
        self.assertEqual(opened(mask).size, (1024, 512))

    def test_a_jpeg_base_above_the_limit_is_sent_as_png(self):
        base, _ = gemini.fit_mask_edit(encoded(Image.new('RGB', (4096, 2048), (10, 20, 30)), 'JPEG'),
                                       mask_of((4096, 2048), (0, 0, 64, 64)))
        self.assertEqual((base['mimeType'], opened(base).format), ('image/png', 'PNG'))


class MaskEditPayloadTests(SimpleTestCase):
    def payload(self, options):
        return gemini.build_payload({
            'assembled': {'groups': [], 'instruction': 'Replace the masked area'}, 'modelDisplay': 'Nano Banana 3',
            'options': options, 'maskEdit': {'baseImage': {'mimeType': 'image/png', 'data': 'BASE'},
                                             'mask': {'mimeType': 'image/png', 'data': 'MASK'}}})

    def test_the_default_background_choices_stay_out_of_a_mask_edit(self):
        # The composer sends 'auto' and MCP 'opaque' by default; a mask edit sends the imageConfig proven in production.
        for options in ({}, {'background': 'auto'}, {'background': 'opaque'}):
            with self.subTest(options=options):
                self.assertEqual(self.payload(options)['generationConfig']['imageConfig'],
                                 {'imageOutputOptions': {'mimeType': 'image/png'}})

    def test_an_explicit_transparent_background_is_still_sent(self):
        self.assertEqual(self.payload({'background': 'transparent'})['generationConfig']['imageConfig'],
                         {'imageOutputOptions': {'mimeType': 'image/png'}, 'background': 'TRANSPARENT'})


class MaskEditExecutionTests(SimpleTestCase):
    def test_a_stored_4k_base_reaches_the_provider_within_the_limit_and_stays_unchanged_in_storage(self):
        storage = StorageService(MemoryAdapter())
        size = (3136, 1344)
        base_bytes = base64.b64decode(encoded(Image.new('RGB', size, (10, 20, 30)))['data'])
        mask_bytes = base64.b64decode(mask_of(size, (0, 0, 800, 600))['data'])
        storage.primary.put('generations/base.png', base_bytes, 'image/png', '')
        storage.primary.put('references/mask.png', mask_bytes, 'image/png', '')
        deps = Dependencies()
        deps.assets, deps.pricing = [], []
        deps.storage = lambda: storage
        deps.assemble = Mock(return_value={'instruction': 'Replace the masked area', 'groups': []})
        deps.gemini_generate = Mock(return_value={'mimeType': 'image/png', 'base64': base64.b64encode(png()).decode()})
        deps.now = lambda: 1
        deps.random_seed = lambda: 1
        item = SimpleNamespace(id='a', model='Nano Banana 3', prompt='p', aspect_ratio='21:9', resolution='2K',
            reference_images=[], seed=1, draft_task_id=None, cost_cents=4, cost_basis='estimated', project_id=None,
            user_id=None, task_id=None, created_at=1, submitted_at=None,
            submission_input={'generationOptions': {'background': 'opaque'},
                              'maskEdit': {'baseImage': '/api/media/generations/base.png', 'mask': '/api/media/references/mask.png'}})
        execute_image(item, signal=Signal(), dependencies=deps, env={})
        payload = deps.gemini_generate.call_args.args[0]
        base, mask = opened(payload['maskEdit']['baseImage']), opened(payload['maskEdit']['mask'])
        self.assertEqual(base.size, mask.size)
        self.assertLessEqual(base.width * base.height, LIMIT)
        self.assertEqual(storage.read_reference_bytes('/api/media/generations/base.png')['bytes'], base_bytes)
        body = gemini.build_payload(payload)
        self.assertEqual(body['generationConfig']['imageConfig'], {'imageOutputOptions': {'mimeType': 'image/png'}})
        self.assertEqual([part.get('imageMetadata', {}).get('referenceType') for part in body['contents'][0]['parts'][:2]],
                         ['BASE_IMAGE', 'MASK'])
