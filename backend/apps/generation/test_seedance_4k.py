"""Opt-in 4K across admission, native provider requests and usage reconciliation."""
import math
from decimal import Decimal
from fractions import Fraction
from unittest.mock import Mock
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from apps.admin_dashboard import tests as fixtures
from apps.admin_dashboard.models import ProviderRate
from apps.authentication.models import User
from apps.generation.models import Generation
from apps.generation.provider_cost import seedance_cost, seedance_estimate
from apps.generation.providers.seedance import video_task_payload, final_video_task_payload, create_video_task, SeedanceError
from apps.generation.seedance_specs import SIZES_4K
from apps.generation.services import enqueue, submission
from apps.generation.services.pricing import compute_cost
from apps.generation.services.paid_guard import seedance_token_estimate, seedance_reservation_cents
from apps.mcp import catalog
from apps.mcp.tools.generate import video_schema


def estimate_4k(seconds, video, ratio=None, at=None):
    return seedance_estimate('Seedance 2.5', resolution='4k', duration=seconds, ratio=ratio, video_input=video, at=at)


class FourKContractTests(SimpleTestCase):
    def test_all_documented_ratios_request_exact_native_4k_mov(self):
        for ratio, (width, height) in SIZES_4K.items():
            with self.subTest(ratio=ratio):
                body = video_task_payload({'modelDisplay': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k',
                                           'ratio': ratio, 'duration': 30, 'generateAudio': True}, {})
                self.assertEqual((body['resolution'], body['ratio'], body['duration'], body['output_format'], body['bitrate_mode']),
                                 ('4k', ratio, 30, 'mov', 'high'))

    def test_edit_extend_frames_and_final_do_not_downgrade(self):
        for mode in ('edit', 'extend'):
            body = video_task_payload({'modelDisplay': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k',
                                       'ratio': 'adaptive', 'taskMode': mode, 'referenceVideoUrls': ['source'], 'duration': 8}, {})
            self.assertEqual((body['resolution'], body['ratio'], body['output_format']), ('4k', 'adaptive', 'mov'))
            self.assertEqual(body['duration'], -1 if mode == 'edit' else 8)
        body = video_task_payload({'modelDisplay': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k',
                                   'ratio': 'adaptive', 'firstFrame': {'url': 'frame'}, 'bitrateMode': 'standard'}, {})
        self.assertEqual((body['resolution'], body['ratio'], body['bitrate_mode']), ('4k', 'adaptive', 'standard'))
        final = final_video_task_payload({'modelDisplay': 'Seedance 2.5', 'draftTaskId': 'draft', 'resolution': '4k'}, {})
        self.assertEqual(final, {'model': 'dreamina-seedance-2-5-260628', 'content': [{'type': 'draft_task', 'draft_task': {'id': 'draft'}}],
                                 'resolution': '4k', 'output_format': 'mov'})
        self.assertEqual(final_video_task_payload({'modelDisplay': 'Seedance 2.5', 'draftTaskId': 'draft'}, {})['resolution'], '1080p')

    def test_invalid_paid_payloads_fail_before_transport(self):
        transport = Mock()
        for extra in ({'draftMode': True}, {'ratio': '2:1'}, {'taskMode': 'extend', 'ratio': '16:9', 'referenceVideoUrls': ['clip']}):
            with self.subTest(extra=extra), self.assertRaises(SeedanceError):
                create_video_task({'modelDisplay': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k', **extra},
                                  transport=transport, env={'ARK_API_KEY': 'mock'})
        transport.request.assert_not_called()



class FourKPricingTests(TestCase):
    def test_every_ratio_estimates_its_own_native_size_rounded_up(self):
        for ratio, (width, height) in SIZES_4K.items():
            with self.subTest(ratio=ratio):
                self.assertEqual(estimate_4k(5, False, ratio), math.ceil(Fraction(width * height * 24 * 5, 1024) * 470 / 1_000_000))

    def test_estimates_holds_and_final_usage_use_4k_rates(self):
        for seconds in (4, 5, 30):
            for video in (False, True):
                with self.subTest(seconds=seconds, video=video):
                    cost = estimate_4k(seconds, video)
                    self.assertEqual(seedance_token_estimate(seconds, '4k', video), cost)
                    self.assertEqual(seedance_reservation_cents(seconds, '4k', video), max(300, cost * 2))
                    self.assertGreaterEqual(estimate_4k(seconds, True), estimate_4k(seconds, False))
        # 3840x2160 for 5 s is 972,000 tokens: 456.84 cents at $4.70 per million, rounded up to 457. With a clip the hold
        # also covers the 30 s of reference video 2.5 accepts at $2.90 per million: 35 s is 6,804,000 tokens, 1973.16 cents.
        self.assertEqual(compute_cost({'model': 'Seedance 2.5', 'resolution': '4k', 'aspectRatio': '16:9', 'duration': 5}, []), 457)
        self.assertEqual(compute_cost({'model': 'Seedance 2.5', 'resolution': '4k', 'aspectRatio': '16:9', 'duration': 5,
                                       'referenceVideos': ['clip']}, []), 1974)
        for video, rate in ((False, 470), (True, 290)):
            self.assertEqual(seedance_cost('Seedance 2.5', resolution='4k', tokens=[1_000_000], video_input=video), rate)
        self.assertIsNone(seedance_cost('Seedance 2.5', resolution='4k', tokens=[float('nan')], video_input=False))

    def test_a_dated_rate_row_reprices_later_jobs_only(self):
        later = enqueue.now_ms() + 60_000
        for video_input, cents in ((False, '600'), (True, '400')):
            ProviderRate.objects.create(provider_model='dreamina-seedance-2-5-260628', component='video_tokens', resolution='4k',
                                        video_input=video_input, unit='per_million_tokens', unit_cost_cents=Decimal(cents),
                                        effective_from=later, source_url='https://example.test/rates', created_at=later)
        for video in (False, True):
            with self.subTest(video=video):
                self.assertEqual(seedance_cost('Seedance 2.5', resolution='4k', tokens=[1_000_000], video_input=video, at=later),
                                 400 if video else 600)
                self.assertEqual(seedance_cost('Seedance 2.5', resolution='4k', tokens=[1_000_000], video_input=video, at=later - 1),
                                 290 if video else 470)
                self.assertGreater(estimate_4k(5, video, '16:9', at=later), estimate_4k(5, video, '16:9', at=later - 1))


class FourKApiTests(TransactionTestCase):
    setUp = fixtures.SettingsTests.setUp
    cookie = fixtures.SettingsTests.cookie

    def post(self, body, suffix=''):
        return self.client.post('/api/generate/video' + suffix, body, content_type='application/json')

    def test_opt_in_default_and_clear_refusals(self):
        self.cookie()
        for ratio in SIZES_4K:
            response = self.post({'model': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k', 'aspectRatio': ratio})
            self.assertEqual(response.status_code, 200, response.content)
            row = Generation.objects.get(pk=response.json()['id'])
            self.assertEqual((row.resolution, row.aspect_ratio, row.draft_mode, row.bitrate_mode), ('4k', ratio, False, 'high'))
            self.assertEqual(row.cost_cents, estimate_4k(5, False, ratio))
        # Web JSON numbers arrive as floats; an explicit duration must price as that duration, not the 30 s fallback.
        response = self.post({'model': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k', 'aspectRatio': '16:9', 'duration': 5})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Generation.objects.get(pk=response.json()['id']).cost_cents, 457)
        response = self.post({'model': 'Seedance 2.5', 'prompt': 'Default'})
        self.assertEqual(Generation.objects.get(pk=response.json()['id']).resolution, '1080p')
        count = Generation.objects.count()
        for extra, message in (({'draftMode': True}, '480p'), ({'aspectRatio': '2:1'}, 'aspect ratio'),
                               ({'firstFrame': 'frame', 'aspectRatio': '16:9'}, 'adaptive'),
                               ({'videoTaskMode': 'bad'}, 'task mode'), ({'duration': 31}, '4-30s'),
                               ({'model': 'Seedance 2.0'}, 'only')):
            response = self.post({'model': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k', **extra})
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn(message, response.json()['error'])
        self.assertEqual(Generation.objects.count(), count)

    def test_final_quote_submit_replay_and_resolution_are_bound(self):
        self.cookie()
        user = User.objects.get(pk=fixtures.UID)
        draft = Generation.objects.create(kind='video', model='Seedance 2.5', status='succeeded', prompt='Draft',
            resolution='480p', aspect_ratio='16:9', duration=5, draft_mode=True, task_id='draft', user_id=user.id,
            created_at=enqueue.now_ms(), updated_at=enqueue.now_ms(), bitrate_mode='high')
        quote = submission.quote_finalize(user, str(draft.id), resolution='4k')
        response = self.post({'sourceGenerationId': str(draft.id), 'resolution': '4k'}, '/finalize')
        self.assertEqual(response.status_code, 200, response.content)
        final = Generation.objects.get(pk=response.json()['id'])
        self.assertEqual((final.resolution, final.cost_cents, final.draft_task_id), ('4k', quote['costCents'], 'draft'))
        replay = self.post({'sourceGenerationId': str(draft.id), 'resolution': '4k'}, '/finalize')
        self.assertEqual(replay.json()['id'], str(final.id))
        default = self.post({'sourceGenerationId': str(draft.id)}, '/finalize')
        self.assertEqual(Generation.objects.get(pk=default.json()['id']).resolution, '1080p')
        bad = self.post({'sourceGenerationId': str(draft.id), 'resolution': '720p'}, '/finalize')
        self.assertEqual(bad.status_code, 400)

    def test_catalog_lists_4k_without_changing_defaults(self):
        model = next(model for model in catalog.offered() if model['id'] == 'seedance-25')
        self.assertEqual(catalog.inputs(model)['resolution'], {'enum': ['480p', '720p', '1080p', '4k'], 'default': '1080p'})

    def test_adaptive_is_offered_for_seedance_25_edit_extend_and_4k_frames(self):
        model = next(model for model in catalog.offered() if model['id'] == 'seedance-25')
        ratios = ['16:9', '9:16', '1:1', '4:3', '3:4', '21:9']
        self.assertEqual(catalog.inputs(model)['aspectRatio']['enum'], ratios)
        self.assertEqual(catalog.inputs(model)['constraints']['adaptiveRatioRequiredAt4kFor'], ['edit', 'extend', 'firstFrame', 'firstLastFrame'])
        self.assertEqual(catalog.inputs(model)['constraints']['adaptiveRatioRequiredForModes'], ['edit', 'extend'])
        self.assertIn('adaptive', video_schema()['properties']['aspectRatio']['enum'])

