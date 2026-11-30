"""Opt-in 4K across admission, native provider requests and usage reconciliation."""
import math
from unittest.mock import Mock, patch
from django.test import SimpleTestCase, TransactionTestCase
from apps.admin_dashboard import tests as fixtures
from apps.authentication.models import User
from apps.generation.models import Generation
from apps.generation.providers.seedance import video_task_payload, final_video_task_payload, create_video_task, SeedanceError
from apps.generation.seedance_specs import SIZES_4K, estimate_4k
from apps.generation.services import enqueue, submission
from apps.generation.services.pricing import compute_cost, seedance_token_cost
from apps.generation.services.paid_guard import seedance_token_estimate, seedance_reservation_cents
from apps.mcp_auth.controls import booked_cents
from apps.mcp import catalog
from apps.mcp.tools.generate import video_schema


class FourKContractTests(SimpleTestCase):
    def test_all_documented_ratios_request_exact_native_4k_mov(self):
        for ratio, (width, height) in SIZES_4K.items():
            with self.subTest(ratio=ratio):
                body = video_task_payload({'modelDisplay': 'Seedance 2.5', 'prompt': 'A lantern', 'resolution': '4k',
                                           'ratio': ratio, 'duration': 30, 'generateAudio': True}, {})
                self.assertEqual((body['resolution'], body['ratio'], body['duration'], body['output_format'], body['bitrate_mode']),
                                 ('4k', ratio, 30, 'mov', 'high'))
                self.assertEqual(estimate_4k(5, False, ratio), math.ceil(width * height * 24 * 5 / 1024 * 470 / 1e6))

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

    @patch('apps.generation.services.pricing.read_pricing', Mock(return_value=[]))
    def test_estimates_holds_and_final_usage_use_4k_rates(self):
        for seconds in (4, 5, 30):
            for video in (False, True):
                cost = estimate_4k(seconds, video)
                self.assertEqual(seedance_token_estimate(seconds, '4k', video), cost)
                self.assertEqual(booked_cents('Seedance 2.5', cost, seconds, '4k', ['clip'] if video else None), cost)
                self.assertEqual(seedance_reservation_cents(seconds, '4k', video), max(300, cost * 2))
                self.assertGreaterEqual(estimate_4k(seconds, True), estimate_4k(seconds))
        self.assertEqual(compute_cost({'model': 'Seedance 2.5', 'resolution': '4k', 'aspectRatio': '16:9', 'duration': 5}, []), 457)
        for video, rate in ((False, 470), (True, 290)):
            self.assertEqual(seedance_token_cost('Seedance 2.5', 1_000_000, video, [], '4k'), rate)
        self.assertIsNone(seedance_token_cost('Seedance 2.5', float('nan'), False, [], '4k'))

    def test_configured_4k_rates_drive_estimates_and_reconciliation_alike(self):
        pricing = [{'model': 'Seedance 2.5 · 4k per-token', 'unitCostCents': 600, 'unit': 'per_million_tokens'},
                   {'model': 'Seedance 2.5 · 4k per-token (video input)', 'unitCostCents': 400, 'unit': 'per_million_tokens'}]
        for video in (False, True):
            estimate = compute_cost({'model': 'Seedance 2.5', 'resolution': '4k', 'aspectRatio': '16:9', 'duration': 5,
                                     'referenceVideos': ['clip'] if video else None}, pricing)
            self.assertEqual(estimate, estimate_4k(5, video, '16:9', (600, 400)))
            self.assertGreater(estimate, estimate_4k(5, video, '16:9'))
            self.assertEqual(booked_cents('Seedance 2.5', estimate, 5, '4k', ['clip'] if video else None), estimate)
            self.assertEqual(seedance_token_cost('Seedance 2.5', 1_000_000, video, pricing, '4k'), 400 if video else 600)
        with patch('apps.generation.services.pricing.read_pricing', return_value=pricing):
            self.assertEqual(seedance_token_estimate(5, '4k', False), estimate_4k(5, False, None, (600, 400)))
            self.assertEqual(seedance_reservation_cents(5, '4k', True), max(300, estimate_4k(5, True, None, (600, 400)) * 2))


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

    def test_adaptive_is_not_offered_outside_4k(self):
        model = next(model for model in catalog.offered() if model['id'] == 'seedance-25')
        ratios = ['16:9', '9:16', '1:1', '4:3', '3:4', '21:9']
        self.assertEqual(catalog.inputs(model)['aspectRatio']['enum'], ratios)
        self.assertEqual(catalog.inputs(model)['constraints']['adaptiveRatioRequiredAt4kFor'], ['edit', 'extend', 'firstFrame', 'firstLastFrame'])
        self.assertNotIn('adaptive', video_schema()['properties']['aspectRatio']['enum'])

