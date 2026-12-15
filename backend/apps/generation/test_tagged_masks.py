"""Nano Banana 3 tagged masks: one paid hard-mask edit per tagged region, chained in order. Mock providers only."""
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TransactionTestCase, override_settings
from PIL import Image

from apps.admin_dashboard import tests as session_fixtures
from apps.media.storage import MemoryAdapter, StorageService
from apps.common.models import ActivityLog
from apps.media.errors import MediaTooLargeError
from .models import Generation
from .serialization import generation_item
from .services import admission, mask_regions
from .services.cancellation import cancel_generation
from .services.image_execution import Dependencies, execute_image
from .test_enqueue import data_url
from .test_image_execution import Signal, png

SIZE = (512, 512)
MODEL = 'Nano Banana 3'


def base_png(size=SIZE):
    output = io.BytesIO()
    Image.new('RGB', size, (60, 80, 110)).save(output, format='PNG')
    return output.getvalue()


def mask_png(box=(0, 0, 256, 256), size=SIZE, mode='RGB', fill=(255, 255, 255), background=(0, 0, 0)):
    image = Image.new(mode, size, background)
    image.paste(Image.new(mode, (box[2] - box[0], box[3] - box[1]), fill), box[:2])
    output = io.BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


def region(tag, box=(0, 0, 256, 256), **extra):
    return {'tag': tag, 'instruction': f'Make the {tag} blue', 'mask': data_url(mask_png(box)), **extra}


def mask_body(regions, **extra):
    return {'model': MODEL, 'prompt': 'Recolour the scene', 'imageMask': {'baseImage': data_url(base_png()), 'regions': regions}, **extra}


@override_settings(ROOT_URLCONF='apps.generation.enqueue_urls')
class TaggedMaskEnqueueTests(TransactionTestCase):
    setUp = session_fixtures.SettingsTests.setUp
    cookie = session_fixtures.SettingsTests.cookie

    def post(self, path, payload):
        with override_settings(VEEVEE_MEDIA_STORAGE=StorageService(MemoryAdapter())):
            return self.client.post('/api/generate/' + path, payload, content_type='application/json')

    def assertRefused(self, payload, fragment):
        before = Generation.objects.count()
        response = self.post('image', payload)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(fragment, response.json()['error'])
        self.assertEqual(Generation.objects.count(), before)

    def test_single_untagged_mask_is_unchanged(self):
        self.cookie()
        response = self.post('image', {'model': MODEL, 'prompt': 'Fix the sky',
            'imageMask': {'baseImage': data_url(base_png()), 'mask': data_url(mask_png())}})
        self.assertEqual(response.status_code, 200, response.content)
        row = Generation.objects.get(pk=response.json()['id'])
        self.assertEqual(Generation.objects.count(), 1)
        self.assertEqual(set(row.submission_input['maskEdit']), {'baseImage', 'mask'})
        self.assertNotIn('maskChain', row.submission_input)
        self.assertEqual(row.prompt, 'Fix the sky')
        stored = generation_item(row)
        self.assertNotIn('maskSteps', stored)
        self.assertNotIn('maskChain', stored)
        self.assertEqual(stored['imageMask'], row.submission_input['maskEdit'])

    def test_single_untagged_mask_keeps_its_output_options(self):
        self.cookie()
        response = self.post('image', {'model': MODEL, 'prompt': 'Fix the sky', 'imageGenerationOptions': {'systemInstruction': 'Be subtle'},
            'imageMask': {'baseImage': data_url(base_png()), 'mask': data_url(mask_png())}})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertRefused({**mask_body([region('Shirt')]), 'imageGenerationOptions': {'systemInstruction': 'Be subtle'}}, 'opaque PNG')

    def test_single_mask_still_requires_mask_and_base(self):
        self.cookie()
        self.assertRefused({'model': MODEL, 'prompt': 'x', 'imageMask': {'baseImage': data_url(base_png())}}, 'imageMask')
        self.assertRefused({'model': MODEL, 'prompt': 'x', 'imageMask': {'mask': data_url(mask_png())}}, 'imageMask')

    def test_tagged_regions_create_one_chained_paid_job_per_region(self):
        self.cookie()
        quote = self.post('image/quote', mask_body([region('Shirt'), region('Hat', (256, 256, 512, 512))]))
        single = self.post('image/quote', {'model': MODEL, 'prompt': 'x',
            'imageMask': {'baseImage': data_url(base_png()), 'mask': data_url(mask_png())}})
        self.assertEqual(quote.status_code, 200, quote.content)
        self.assertEqual(quote.json()['generationCount'], 2)
        self.assertEqual(quote.json()['costCents'], 2 * single.json()['costCents'])
        self.assertNotIn('generationCount', single.json())
        self.assertEqual(Generation.objects.count(), 0)

        response = self.post('image', mask_body([region('Shirt'), region('Hat', (256, 256, 512, 512))]))
        self.assertEqual(response.status_code, 200, response.content)
        first, second = Generation.objects.order_by('created_at', 'id')
        self.assertEqual(Generation.objects.count(), 2)
        for index, row in enumerate((first, second)):
            self.assertEqual(row.status, 'queued')
            self.assertEqual(row.cost_cents, single.json()['costCents'])
            self.assertEqual(set(row.submission_input['maskEdit']), {'baseImage', 'mask'})
            info = row.submission_input['maskChain']
            self.assertEqual((info['index'], info['count'], info['rootId']), (index, 2, str(first.id)))
        self.assertIsNone(first.submission_input['maskChain']['previousId'])
        self.assertEqual(second.submission_input['maskChain']['previousId'], str(first.id))
        self.assertIn('Region Shirt: Make the Shirt blue', first.prompt)
        self.assertIn('Region Hat: Make the Hat blue', second.prompt)
        self.assertEqual(second.submission_input['maskChain']['originalPrompt'], 'Recolour the scene')

        logged = ActivityLog.objects.filter(action='generate').order_by('created_at')
        self.assertEqual(sorted((entry.detail['id'], entry.detail['costCents']) for entry in logged),
                         sorted((str(row.id), row.cost_cents) for row in (first, second)))

        item = response.json()
        self.assertTrue(item['canCancel'])
        self.assertEqual([(s['tag'], s['instruction'], s['status']) for s in item['maskSteps']],
                         [('Shirt', 'Make the Shirt blue', 'queued'), ('Hat', 'Make the Hat blue', 'queued')])
        self.assertEqual([r['tag'] for r in item['imageMask']['regions']], ['Shirt', 'Hat'])

    def test_limits_and_shape_are_validated_before_any_row_exists(self):
        self.cookie()
        self.assertRefused(mask_body([region(f'R{i}') for i in range(5)]), '1 to 4')
        self.assertRefused(mask_body([]), '1 to 4')
        self.assertRefused(mask_body([region('Shirt'), region('shirt')]), 'unique')
        self.assertRefused(mask_body([{**region('Shirt'), 'instruction': ' '}]), 'instruction')
        self.assertRefused(mask_body([{**region('Shirt'), 'tag': 'x' * 81}]), 'tag')
        self.assertRefused(mask_body(['Shirt']), 'object')
        both = mask_body([region('Shirt')])
        both['imageMask']['mask'] = data_url(mask_png())
        self.assertRefused(both, 'either')
        self.assertRefused({**mask_body([region('Shirt')]), 'imageTask': 'SVG_LAYERING'}, 'cannot be combined')
        self.assertRefused({**mask_body([region('Shirt')]), 'imageBackground': 'transparent'}, 'opaque PNG')

    def test_a_base_above_the_masked_editing_limit_is_admitted_and_a_tiny_one_refused(self):
        # Production users masked 4K Nano Banana 3 outputs (3136x1344); the worker scales such pairs to the provider limit.
        self.cookie()
        large = (3136, 1344)
        body = {'model': MODEL, 'prompt': 'Recolour the scene', 'imageMask': {'baseImage': data_url(base_png(large)),
                'regions': [region('Shirt', mask=data_url(mask_png(size=large)))]}}
        response = self.post('image', body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Generation.objects.count(), 1)
        tiny = (256, 256)
        self.assertRefused({'model': MODEL, 'prompt': 'x', 'imageMask': {'baseImage': data_url(base_png(tiny)),
                            'regions': [region('Shirt', mask=data_url(mask_png(box=(0, 0, 64, 64), size=tiny)))]}}, '0.26 MP')

    def test_an_oversized_declared_mask_is_refused_before_it_is_decoded(self):
        self.cookie()
        output = io.BytesIO()
        Image.new('1', (8193, 8193)).save(output, format='PNG')
        oversized = region('Shirt', mask=data_url(output.getvalue()))
        from PIL import ImageFile
        decoded, load = [], ImageFile.ImageFile.load
        def record(image):
            decoded.append(image.size)
            return load(image)
        with patch.object(ImageFile.ImageFile, 'load', record):
            self.assertRefused(mask_body([oversized]), '67.1 MP')
        self.assertNotIn((8193, 8193), decoded)

    def test_mask_images_must_be_binary_png_matching_the_base(self):
        self.cookie()
        gray = region('Shirt', mask=data_url(mask_png(fill=(128, 128, 128))))
        self.assertRefused(mask_body([gray]), 'white editable')
        empty = region('Shirt', mask=data_url(mask_png(fill=(0, 0, 0))))
        self.assertRefused(mask_body([empty]), 'white editable')
        wrong = region('Shirt', mask=data_url(mask_png(size=(512, 640))))
        self.assertRefused(mask_body([wrong]), 'matching the base')
        output = io.BytesIO()
        Image.new('RGB', SIZE, (255, 255, 255)).save(output, format='JPEG')
        self.assertRefused(mask_body([region('Shirt', mask=data_url(output.getvalue(), 'image/jpeg'))]), 'lossless PNG')

    def test_stored_mask_reads_are_bounded(self):
        storage = StorageService(MemoryAdapter())
        storage.primary.put('generations/huge.png', b'\0' * (mask_regions.MAX_MASK_BYTES + 1), 'image/png', '')
        with self.assertRaises(MediaTooLargeError):
            mask_regions.validate_images({'baseImage': data_url(base_png()),
                'regions': [{'tag': 'Shirt', 'instruction': 'Blue', 'mask': '/api/media/generations/huge.png'}]}, storage)

    def test_tagged_masks_are_refused_by_models_without_mask_editing(self):
        self.cookie()
        self.assertRefused({**mask_body([region('Shirt')]), 'model': 'Nano Banana Pro'}, 'mask editing')


class TaggedMaskChainTests(TransactionTestCase):
    """Admission order, failure skipping, cancellation and the provider payload, through the service layer."""
    setUp = session_fixtures.SettingsTests.setUp

    def make_chain(self, count=3):
        from uuid import uuid4
        from .services.enqueue import now_ms
        ids = [uuid4() for _ in range(count)]
        rows = []
        for index, identifier in enumerate(ids):
            rows.append(Generation.objects.create(id=identifier, kind='image', status='queued', prompt=f'p{index}', model=MODEL,
                aspect_ratio='1:1', created_at=now_ms() + index, updated_at=now_ms() + index, user_id=session_fixtures.UID,
                submission_input={'maskEdit': {'baseImage': '/api/media/base.png', 'mask': f'/api/media/mask{index}.png'},
                    'maskChain': {'rootId': str(ids[0]), 'index': index, 'count': count, 'tag': f'T{index}',
                        'instruction': f'do {index}', 'previousId': str(ids[index - 1]) if index else None,
                        'originalPrompt': 'p'}}))
        return rows

    def test_a_region_waits_for_its_predecessor_and_starts_after_success(self):
        first, second, third = self.make_chain()
        self.assertTrue(mask_regions.ready(first))
        self.assertFalse(mask_regions.ready(second))
        Generation.objects.filter(pk=first.pk).update(status='running')
        self.assertFalse(mask_regions.ready(second))
        Generation.objects.filter(pk=first.pk).update(status='succeeded', url='/api/media/generations/one.png')
        self.assertTrue(mask_regions.ready(second))
        self.assertFalse(mask_regions.ready(third))
        self.assertEqual(Generation.objects.get(pk=second.pk).status, 'queued')

    def test_a_failed_region_skips_the_rest_without_billing_them(self):
        first, second, third = self.make_chain()
        Generation.objects.filter(pk=first.pk).update(status='failed')
        self.assertFalse(mask_regions.ready(second))
        for row in (second, third):
            row.refresh_from_db()
            self.assertEqual((row.status, row.provider_status, row.cost_cents), ('cancelled', 'MASK_SKIPPED', 0))
        self.assertEqual(Generation.objects.get(pk=first.pk).status, 'failed')

    def test_cancel_stops_remaining_regions_and_keeps_finished_output(self):
        first, second, third = self.make_chain()
        Generation.objects.filter(pk=first.pk).update(status='succeeded', url='/api/media/generations/one.png')
        item, message = mask_regions.cancel(Generation.objects.get(pk=first.pk))
        self.assertIn('will finish and be kept', message)
        self.assertEqual(Generation.objects.get(pk=first.pk).status, 'succeeded')
        for row in (second, third):
            row.refresh_from_db()
            self.assertEqual((row.status, row.cost_cents), ('cancelled', 0))

    def test_stop_from_any_region_cancels_every_queued_region(self):
        first, second, third, fourth = self.make_chain(4)
        Generation.objects.filter(pk=first.pk).update(status='running')
        actor = SimpleNamespace(id=session_fixtures.UID, role='user')
        item, _ = cancel_generation(fourth.id, actor)
        self.assertEqual(Generation.objects.get(pk=first.pk).status, 'running')
        for row in (second, third, fourth):
            row.refresh_from_db()
            self.assertEqual((row.status, row.cost_cents), ('cancelled', 0))
        self.assertFalse(generation_item(item)['canCancel'])

    def test_regions_waiting_on_a_predecessor_hold_no_queue_place(self):
        from .services.enqueue import now_ms
        first, second, third = self.make_chain()
        Generation.objects.filter(pk=first.pk).update(status='running')
        later = Generation.objects.create(kind='image', status='queued', prompt='other', model=MODEL, aspect_ratio='1:1',
            created_at=now_ms() + 10, updated_at=now_ms() + 10, user_id=session_fixtures.UID)
        current = admission.snapshot(later, now=now_ms(), best_of=1)
        self.assertTrue(current['user_eligible'])
        self.assertEqual(current['older'], 0)
        self.assertFalse(admission.snapshot(second, now=now_ms(), best_of=1)['user_eligible'])
        Generation.objects.filter(pk=first.pk).update(status='succeeded', url='/api/media/generations/one.png')
        self.assertTrue(admission.snapshot(second, now=now_ms(), best_of=1)['user_eligible'])
        self.assertFalse(admission.snapshot(third, now=now_ms(), best_of=1)['user_eligible'])

    def test_a_later_region_edits_the_previous_output_not_the_original_base(self):
        first, second, _ = self.make_chain()
        Generation.objects.filter(pk=first.pk).update(status='succeeded', url='/api/media/generations/one.png')
        self.assertEqual(mask_regions.base_image(first, '/api/media/base.png'), '/api/media/base.png')
        self.assertEqual(mask_regions.base_image(second, '/api/media/base.png'), '/api/media/generations/one.png')
        Generation.objects.filter(pk=first.pk).update(status='failed', url=None)
        with self.assertRaises(ValueError):
            mask_regions.base_image(second, '/api/media/base.png')

    def test_detail_serialization_lists_every_tag_with_its_status_and_output(self):
        first, second, third = self.make_chain()
        Generation.objects.filter(pk=first.pk).update(status='succeeded', url='/api/media/generations/one.png')
        item = generation_item(Generation.objects.get(pk=first.pk))
        self.assertEqual([(s['tag'], s['instruction'], s['status']) for s in item['maskSteps']],
                         [('T0', 'do 0', 'succeeded'), ('T1', 'do 1', 'queued'), ('T2', 'do 2', 'queued')])
        self.assertEqual(item['maskSteps'][0]['url'], '/api/media/generations/one.png')
        self.assertEqual(item['maskChain']['count'], 3)
        self.assertEqual([r['tag'] for r in item['imageMask']['regions']], ['T0', 'T1', 'T2'])
        self.assertEqual(item['imageMask']['baseImage'], '/api/media/base.png')
        # A retry from the details view clones these regions back into the composer.
        self.assertEqual(item['imageMask']['regions'][1]['mask'], '/api/media/mask1.png')


    def test_listing_reads_every_chain_step_in_one_query_regardless_of_page_size(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from .services.reads import get_generations
        owner = SimpleNamespace(id=session_fixtures.UID, role='user')
        counts = []
        for size in (1, 4):
            ids = [str(row.id) for row in self.make_chain(size)]
            with CaptureQueriesContext(connection) as queries:
                items = get_generations(ids, user=owner)['items']
            self.assertEqual([len(item['maskSteps']) for item in items], [size] * size)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

    def test_a_step_moved_into_a_hidden_project_is_not_summarized_beside_the_others(self):
        from uuid import uuid4
        from apps.projects.models import Project
        from .services.reads import get_generations
        shared = Project.objects.create(id=uuid4(), name='Shared', access='all', created_at=1, updated_at=1)
        private = Project.objects.create(id=uuid4(), name='Private', access='users', created_by=session_fixtures.UID,
            created_at=1, updated_at=1)
        first, second = self.make_chain(2)
        Generation.objects.filter(pk__in=[first.pk, second.pk]).update(project_id=shared.id)
        Generation.objects.filter(pk=first.pk).update(project_id=private.id, url='/api/media/generations/hidden.png',
            status='succeeded')
        viewer = SimpleNamespace(id=str(uuid4()), role='user')
        result = get_generations([str(first.id), str(second.id)], user=viewer)
        self.assertEqual(result['missing'], [str(first.id)])
        [item] = result['items']
        self.assertEqual([step['id'] for step in item['maskSteps']], [str(second.id)])
        self.assertEqual([r['tag'] for r in item['imageMask']['regions']], ['T1'])
        self.assertNotIn('T0', json.dumps(item['maskSteps']) + json.dumps(item['imageMask']))
        self.assertNotIn('hidden.png', json.dumps(item))
        self.assertNotIn('do 0', json.dumps(item))

class TaggedMaskExecutionTests(TransactionTestCase):
    """The provider sees exactly one BASE_IMAGE and one MASK per call; the mock provider replaces Gemini."""
    setUp = session_fixtures.SettingsTests.setUp

    def test_each_step_sends_one_base_and_one_mask_to_the_mocked_provider(self):
        storage = StorageService(MemoryAdapter())
        deps = Dependencies()
        deps.assets, deps.pricing = [], []
        deps.storage = lambda: storage
        deps.assemble = Mock(return_value={'instruction': 'Region T1: do 1', 'groups': []})
        deps.gemini_generate = Mock(return_value={'mimeType': 'image/png', 'base64': base64.b64encode(png()).decode()})
        deps.now = lambda: 1
        deps.random_seed = lambda: 1
        stored = {'uploads/base.png': base64.b64encode(base_png()).decode(), 'uploads/mask.png': base64.b64encode(mask_png()).decode()}
        read = Mock(side_effect=lambda ref, **_: {'mimeType': 'image/png', 'data': stored[ref]})
        storage.read_as_base64 = read
        first = SimpleNamespace(id='a', model=MODEL, prompt='p', aspect_ratio='1:1', resolution='1K', reference_images=[], seed=1,
            draft_task_id=None, cost_cents=4, cost_basis='estimated', project_id=None, user_id=None, task_id=None, created_at=1,
            submitted_at=None, submission_input={'maskEdit': {'baseImage': 'uploads/base.png', 'mask': 'uploads/mask.png'}})
        execute_image(first, signal=Signal(), dependencies=deps, env={})
        payload = deps.gemini_generate.call_args.args[0]
        # Within the masked-editing limit, the stored bytes are sent unchanged.
        self.assertEqual(payload['maskEdit'], {'baseImage': {'mimeType': 'image/png', 'data': stored['uploads/base.png']},
                                               'mask': {'mimeType': 'image/png', 'data': stored['uploads/mask.png']}})
        self.assertEqual(deps.gemini_generate.call_count, 1)
        self.assertEqual(json.dumps(sorted(payload['maskEdit'])), '["baseImage", "mask"]')
