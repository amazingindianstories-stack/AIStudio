"""ByteDance cost and price to the cent (docs/architecture/pricing.md): Seedance estimates and token settlement for every
resolution and video input, Seedream pixel tiers, what each cost_basis counts, the user price margin, the poller's
billed failures, the billing resolver and the historical correction command.

Expected amounts come from the BytePlus list prices written out here, not from the rate table, so a wrong seed fails.
"""
import io
import json
import math
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from apps.admin_dashboard.models import PricePolicy, Pricing, ProviderRate
from apps.integrations.transport import ProviderError
from apps.mcp_auth import controls
from . import cost_basis, provider_cost, seedance_specs
from .management.commands import reconcile_generation_costs as correction
from .models import Generation, GenerationCostAdjustment
from .services import cost_resolution, executor, poller
from .services.deadline import NOT_SENT_MESSAGE, Cancellation
from .services.image_execution import seedream_billing
from .services.pricing import compute_cost

# BytePlus list prices in cents per million tokens: (no video input, with video input), read 2026-12-03.
SEEDANCE = {
    'Seedance 2.5': {'480p': (1070, 640), '720p': (1070, 640), '1080p': (1170, 700), '4k': (470, 290)},
    'Seedance 2.0': {'480p': (700, 430), '720p': (700, 430), '1080p': (770, 470)},
    'Seedance 2.0 Mini': {'480p': (350, 210), '720p': (350, 210)},
}
# Reference-clip seconds an estimate reserves: 2.5's documented total, else 15.
INPUT_SECONDS = {'Seedance 2.5': 30, 'Seedance 2.0': 15, 'Seedance 2.0 Mini': 15}
HOUR = 3600 * 1000


def expected_estimate(model, resolution, ratio, seconds, video):
    sizes = (seedance_specs.SIZES_25 if model == 'Seedance 2.5' else seedance_specs.SIZES_20)[resolution]
    width, height = sizes.get(ratio) or max(sizes.values(), key=lambda size: size[0] * size[1])
    per_second = Fraction(width * height * 24, 1024)
    plain, with_video = SEEDANCE[model][resolution]
    amount = per_second * seconds * plain
    if video:
        amount = max(amount, per_second * (seconds + INPUT_SECONDS[model]) * with_video)
    return math.ceil(amount / 1_000_000)


def generation(**values):
    now = executor.now_ms()
    return Generation.objects.create(**{'kind': 'video', 'status': 'succeeded', 'model': 'Seedance 2.5', 'prompt': 'fixture',
                                        'aspect_ratio': '16:9', 'resolution': '1080p', 'duration': 5, 'user_id': uuid4(),
                                        'cost_cents': 100, 'created_at': now, 'updated_at': now, **values})


def before_release(item):
    """Make a row look written before migration 0015 (no margin stamped)."""
    with connection.cursor() as cursor:
        cursor.execute('UPDATE generations SET price_margin_bps = NULL WHERE id = %s', [item.id])
    item.refresh_from_db()
    return item


class SeedanceEstimateTests(TestCase):
    def test_every_model_resolution_ratio_and_video_input_holds_the_list_price_rounded_up(self):
        for model, resolutions in SEEDANCE.items():
            for resolution in resolutions:
                sizes = seedance_specs.SIZES_25 if model == 'Seedance 2.5' else seedance_specs.SIZES_20
                for ratio in [*sizes[resolution], 'adaptive']:
                    for seconds in (4, 15):
                        for video in (False, True):
                            with self.subTest(model=model, resolution=resolution, ratio=ratio, seconds=seconds, video=video):
                                self.assertEqual(provider_cost.seedance_estimate(model, resolution=resolution, duration=seconds,
                                                                                 ratio=ratio, video_input=video),
                                                 expected_estimate(model, resolution, ratio, seconds, video))

    def test_quotes_to_the_cent(self):
        cases = [
            # 1920x1080 is 48,600 tokens a second; 5 s at $11.70/M is 284.31 cents.
            ({'model': 'Seedance 2.5', 'resolution': '1080p', 'aspectRatio': '16:9', 'duration': 5}, 285),
            # With a clip the hold is 35 s of tokens at $7.00/M: 1190.7 cents.
            ({'model': 'Seedance 2.5', 'resolution': '1080p', 'aspectRatio': '16:9', 'duration': 5, 'referenceVideos': ['clip']}, 1191),
            # 854x480 is 9,607.5 tokens a second at $10.70/M: 51.40 cents.
            ({'model': 'Seedance 2.5', 'resolution': '480p', 'aspectRatio': '16:9', 'duration': 5}, 52),
            ({'model': 'Seedance 2.5', 'resolution': '720p', 'aspectRatio': '9:16', 'duration': 5}, 116),
            ({'model': 'Seedance 2.5', 'resolution': '4k', 'aspectRatio': '16:9', 'duration': 5}, 457),
            # Seedance 2.0 at 480p 16:9 is 864x496 (10,044 tokens a second) at $7.00/M: 35.15 cents.
            ({'model': 'Seedance 2.0', 'resolution': '480p', 'aspectRatio': '16:9', 'duration': 5}, 36),
            ({'model': 'Seedance 2.0', 'resolution': '1080p', 'aspectRatio': '16:9', 'duration': 5}, 188),
            ({'model': 'Seedance 2.0', 'resolution': '1080p', 'aspectRatio': '16:9', 'duration': 5, 'referenceVideos': ['clip']}, 457),
            ({'model': 'Seedance 2.0 Mini', 'resolution': '720p', 'aspectRatio': '16:9', 'duration': 5}, 38),
            ({'model': 'Seedance 2.0 Mini', 'resolution': '720p', 'aspectRatio': '16:9', 'duration': 5, 'referenceVideos': ['clip']}, 91),
        ]
        for request, cents in cases:
            with self.subTest(request=request):
                self.assertEqual(compute_cost(request, []), cents)

    def test_a_draft_is_held_at_480p_and_its_final_at_the_largest_size_of_the_final_resolution(self):
        draft = {'model': 'Seedance 2.5', 'resolution': '480p', 'aspectRatio': '16:9', 'duration': 5}
        self.assertEqual(compute_cost(draft, []), 52)
        final = {'model': 'Seedance 2.5', 'resolution': '1080p', 'aspectRatio': '16:9', 'duration': 5, 'draftTaskId': 'draft-task'}
        # The final takes the draft's ratio, unknown here: 21:9 2206x946 is the largest 1080p size (286.13 cents).
        self.assertEqual(compute_cost(final, []), 287)
        self.assertEqual(compute_cost({**final, 'referenceVideos': ['clip']}, []), expected_estimate('Seedance 2.5', '1080p', None, 5, True))

    def test_reported_tokens_are_priced_at_the_jobs_resolution_and_video_input_half_up_once(self):
        for model, resolutions in SEEDANCE.items():
            for resolution, (plain, with_video) in resolutions.items():
                for video, rate in ((False, plain), (True, with_video)):
                    with self.subTest(model=model, resolution=resolution, video=video):
                        self.assertEqual(provider_cost.seedance_cost(model, resolution=resolution, tokens=[1_000_000],
                                                                     video_input=video), rate)
        cost = lambda tokens, **kwargs: provider_cost.seedance_cost('Seedance 2.0', resolution='720p', tokens=tokens,
                                                                    video_input=False, **kwargs)
        self.assertEqual((cost([5000]), cost([4999])), (4, 3), '3.5 cents rounds up, 3.4993 down')
        # Two rendered candidates of 243,000 tokens at $11.70/M: 568.62 cents, rounded once (not 284 + 284).
        self.assertEqual(provider_cost.seedance_cost('Seedance 2.5', resolution='1080p', tokens=[243000, 243000], video_input=False), 569)
        self.assertIsNone(cost([1000, None]))
        self.assertIsNone(cost([]))
        self.assertIsNone(cost([-1]))

    def test_a_model_or_resolution_without_a_rate_is_refused_never_free(self):
        with self.assertRaisesMessage(ValueError, 'no video tokens rate at 1080p'):
            provider_cost.seedance_estimate('Seedance 2.0 Mini', resolution='1080p', duration=5, ratio='16:9', video_input=False)
        ProviderRate.objects.filter(provider_model='dreamina-seedance-2-5-260628').delete()
        with self.assertRaisesMessage(ValueError, 'has no provider rate'):
            compute_cost({'model': 'Seedance 2.5', 'resolution': '720p', 'aspectRatio': '16:9', 'duration': 5}, [])


class SeedreamTierTests(TestCase):
    def one(self, pixels, model='Seedream 5.5'):
        return provider_cost.Rates(model).tier(pixels)

    def test_seedream_5_5_pixel_tier_boundaries(self):
        self.assertEqual(self.one(2_601_123), 2)
        self.assertEqual(self.one(2_601_124), Fraction('3.5'))
        self.assertEqual(self.one(4_624_220), Fraction('3.5'))
        self.assertEqual(self.one(4_624_221), Fraction('7.9'))
        self.assertEqual(self.one(8_294_400), Fraction('7.9'))
        with self.assertRaisesMessage(ValueError, 'no output rate for a 8294401-pixel image'):
            self.one(8_294_401)

    def test_seedream_5_0_pro_tiers(self):
        self.assertEqual(self.one(2_610_000, 'Seedream 5.0 Pro'), Fraction('4.5'))
        self.assertEqual(self.one(2_610_001, 'Seedream 5.0 Pro'), 9)

    def test_layers_bill_each_image_at_its_own_tier_plus_every_input(self):
        sizes = [(2048, 2048), (1024, 1024), (2560, 1440), (3840, 2160)]
        # 3.5 + 2.0 + 3.5 + 7.9 + 2 x 0.8 = 18.5 cents, half up.
        self.assertEqual(provider_cost.seedream_cost('Seedream 5.5', sizes=sizes, inputs=2), 19)
        self.assertEqual(provider_cost.seedream_cost('Seedream 5.5', sizes=[(1024, 1024)], inputs=0), 2)

    def test_seedream_5_0_pro_does_not_bill_its_first_input(self):
        self.assertEqual(provider_cost.seedream_cost('Seedream 5.0 Pro', sizes=[(2048, 2048)], inputs=3), 10)   # 9.0 + 2 x 0.3
        self.assertEqual(provider_cost.seedream_cost('Seedream 5.0 Pro', sizes=[(1024, 1024)], inputs=1), 5)    # 4.5
        self.assertEqual(provider_cost.seedream_cost('Seedream 5.0 Pro', sizes=[(1024, 1024)], inputs=0), 5)

    def test_quotes_hold_the_requested_size_for_every_possible_output(self):
        self.assertEqual(compute_cost({'model': 'Seedream 5.5', 'resolution': '2K', 'aspectRatio': '1:1', 'referenceCount': 1}, []), 4)
        layers = {'model': 'Seedream 5.5', 'resolution': '2K', 'aspectRatio': '16:9', 'submissionInput': {'layers': {'maxImages': 4}}}
        self.assertEqual(compute_cost(layers, []), 14)   # 4 x 3.5

    def test_settlement_reads_the_images_the_response_reports(self):
        usage = {'generatedImages': 2, 'sizes': ['2048x2048'], 'requestedSize': '1024x1024', 'inputs': 1}
        self.assertEqual(provider_cost.seedream_usage_cost('Seedream 5.5', usage), 6)   # 3.5 + 2.0 + 0.8 = 6.3
        self.assertEqual(provider_cost.seedream_usage_cost('Seedream 5.5', {'generatedImages': 0, 'inputs': 2, 'requestedSize': '1024x1024'}), 2)
        self.assertIsNone(provider_cost.seedream_usage_cost('Seedream 5.5', {'generatedImages': None}))
        self.assertIsNone(provider_cost.seedream_usage_cost('Seedream 5.5', {'generatedImages': 1}))

    def test_a_failed_seedream_call_is_billed_for_what_it_generated(self):
        item = SimpleNamespace(model='Seedream 5.5', submitted_at=None, created_at=executor.now_ms())
        generated = {'generatedImages': 1, 'sizes': ['2048x2048'], 'inputs': 0}
        self.assertEqual(seedream_billing(item, generated),
                         {'cost_cents': 4, 'cost_basis': cost_basis.BILLED_FAILED, 'provider_usage': generated})
        nothing = {'generatedImages': 0, 'requestedSize': '1024x1024', 'inputs': 0}
        self.assertEqual(seedream_billing(item, nothing), {'cost_cents': 0, 'cost_basis': cost_basis.NOT_BILLED, 'provider_usage': nothing})
        inputs_only = {**nothing, 'inputs': 2}
        self.assertEqual(seedream_billing(item, inputs_only),
                         {'cost_cents': 2, 'cost_basis': cost_basis.BILLING_UNCONFIRMED, 'provider_usage': inputs_only})
        self.assertEqual(seedream_billing(item, {'generatedImages': None}),
                         {'cost_basis': cost_basis.BILLING_UNCONFIRMED, 'provider_usage': {'generatedImages': None}})

    def test_omnihuman_bills_seven_cents_an_output_second(self):
        self.assertEqual(provider_cost.omnihuman_estimate('OmniHuman 2.0', duration=12), 84)


class DatedRateTests(TestCase):
    def test_a_new_rate_reprices_only_jobs_from_its_effective_time(self):
        ProviderRate.objects.create(provider_model='dreamina-seedance-2-5-260628', component='video_tokens', resolution='1080p',
                                    video_input=False, unit='per_million_tokens', unit_cost_cents=1200, effective_from=5000,
                                    source_url='https://example.invalid', created_at=1)
        cost = lambda at: provider_cost.seedance_cost('Seedance 2.5', resolution='1080p', tokens=[1_000_000], video_input=False, at=at)
        self.assertEqual((cost(4999), cost(5000)), (1170, 1200))
        self.assertEqual(provider_cost.seedance_cost('Seedance 2.5', resolution='1080p', tokens=[1_000_000], video_input=True, at=5000), 700)


class CountedCentsTests(TestCase):
    def test_every_cost_basis(self):
        counted = {basis: controls.counted_cents(basis, 320) for basis in cost_basis.ALL}
        self.assertEqual(counted, {'estimated': 320, 'reconciled': 320, 'billed_failed': 320, 'not_billed': 0,
                                   'billing_unconfirmed': 320, 'cancelled_before_submission': 0,
                                   'cancelled_billing_unconfirmed': 320})
        self.assertEqual(controls.counted_cents('reconciled', None), 0)

    def test_spend_sums_the_price_of_every_row_the_provider_may_have_billed(self):
        rows = [generation(cost_cents=100, cost_basis=basis) for basis in cost_basis.ALL]
        self.assertEqual(controls._generation_cents(Generation.objects.filter(id__in=[row.id for row in rows])), 500)


class MarginTests(TestCase):
    def test_no_policy_charges_the_cost(self):
        item = generation(cost_cents=284)
        self.assertEqual((item.price_margin_bps, item.price_cents), (0, 284))
        self.assertEqual(cost_basis.user_price('Seedance 2.5', 284), 284)

    def test_a_margin_is_stamped_on_new_rows_and_kept_after_the_policy_changes(self):
        PricePolicy.objects.create(model='Seedance 2.5', margin_bps=1250, updated_at=1)
        item = generation(cost_cents=284)
        self.assertEqual((item.price_margin_bps, item.price_cents), (1250, 320))   # 284 + 35.5, half up
        self.assertEqual(cost_basis.price_of(284, 1250), 320)
        self.assertEqual(cost_basis.user_price('Seedance 2.5', 284), 320)
        PricePolicy.objects.filter(model='Seedance 2.5').update(margin_bps=0)
        Generation.objects.filter(pk=item.pk).update(cost_cents=300)
        item.refresh_from_db()
        self.assertEqual((item.price_margin_bps, item.price_cents), (1250, 338), 'a later policy never reprices earlier work')
        self.assertEqual(generation(cost_cents=300).price_cents, 300)

    def test_a_row_from_before_prices_reads_its_cost(self):
        item = before_release(generation(cost_cents=284))
        self.assertIsNone(item.price_margin_bps)
        self.assertEqual(cost_basis.item_price(item), 284)


class FailureCostTests(SimpleTestCase):
    def cost(self, error, *, model='Seedance 2.5', started=True, terminal=True):
        return executor.failure_cost(SimpleNamespace(model=model), error, SimpleNamespace(request_started=started), terminal=terminal)

    def test_only_certain_refusals_are_free(self):
        free = {'cost_cents': 0, 'cost_basis': cost_basis.NOT_BILLED}
        self.assertEqual(self.cost(ProviderError('bad request', status=400)), free)
        self.assertEqual(self.cost(ProviderError('content', status=422), model='Seedream 5.5'), free)
        self.assertEqual(self.cost(IOError('dns'), started=False), free)
        self.assertEqual(self.cost(ProviderError('timeout', status=408)), {'cost_basis': cost_basis.BILLING_UNCONFIRMED})
        self.assertEqual(self.cost(ProviderError('overloaded', status=503)), {'cost_basis': cost_basis.BILLING_UNCONFIRMED})
        self.assertEqual(self.cost(TimeoutError('read'), terminal=False), {'cost_basis': cost_basis.BILLING_UNCONFIRMED})
        self.assertEqual(self.cost(ProviderError('bad request', status=400), model='Nano Banana Pro'), {})
        billed = {'cost_cents': 4, 'cost_basis': cost_basis.BILLED_FAILED}
        error = ProviderError('save failed')
        error.billing = billed
        self.assertEqual(self.cost(error), billed)


class PollerBillingTests(TransactionTestCase):
    def job(self, **values):
        return Generation.objects.create(**{'kind': 'video', 'status': 'running', 'model': 'Seedance 2.5', 'resolution': '1080p',
            'prompt': 'isolated fixture', 'aspect_ratio': '16:9', 'duration': 5, 'task_id': 'task-original', 'user_id': uuid4(),
            'cost_cents': 285, 'created_at': 100, 'updated_at': 200, **values})

    def deps(self, **values):
        return poller.Dependencies(now=lambda: 10000, mock=lambda: False, publish=lambda item: None, **values)

    def test_a_download_that_never_works_is_billed_at_the_reported_tokens(self):
        item = self.job()
        done = {'status': 'succeeded', 'providerStatus': 'succeeded', 'videoUrl': 'https://fixture.invalid/master.mov',
                'completionTokens': 245025}
        deps = self.deps(get_video=lambda *args, **kwargs: done, save_url=Mock(side_effect=IOError('403 link expired')))
        outcome = None
        for _ in range(500):
            outcome = poller.advance(item, dependencies=deps)
            if outcome['kind'] != 'poll_error':
                break
            item.refresh_from_db()
        row = outcome['item']
        self.assertEqual((row.status, row.error), ('failed', poller.DOWNLOAD_ABANDONED))
        # 245,025 tokens at $11.70/M is 286.68 cents.
        self.assertEqual((row.cost_cents, row.price_cents, row.cost_basis, row.provider_usage),
                         (287, 287, cost_basis.BILLED_FAILED, {'tokens': [245025]}))

    def test_a_download_failure_without_tokens_keeps_the_estimate_as_billed(self):
        item = self.job()
        done = {'status': 'succeeded', 'videoUrl': 'https://fixture.invalid/master.mov'}
        deps = self.deps(get_video=lambda *args, **kwargs: done, save_url=Mock(side_effect=IOError('403')))
        for _ in range(500):
            outcome = poller.advance(item, dependencies=deps)
            if outcome['kind'] != 'poll_error':
                break
            item.refresh_from_db()
        self.assertEqual((outcome['item'].cost_cents, outcome['item'].cost_basis), (285, cost_basis.BILLED_FAILED))

    def test_a_task_modelark_failed_is_free_and_an_expired_one_unconfirmed(self):
        for provider_status, cents, basis in (('failed', 0, cost_basis.NOT_BILLED), ('expired', 285, cost_basis.BILLING_UNCONFIRMED)):
            with self.subTest(provider_status=provider_status):
                item = self.job()
                result = {'status': 'failed', 'providerStatus': provider_status, 'error': 'The task failed.'}
                row = poller.advance(item, dependencies=self.deps(get_video=lambda *args, **kwargs: result))['item']
                self.assertEqual((row.status, row.cost_cents, row.cost_basis, row.provider_usage),
                                 ('failed', cents, basis, {'taskIds': ['task-original']}))

    def test_a_cancelled_task_keeps_its_estimate_unconfirmed_with_its_task_for_the_resolver(self):
        item = self.job()
        row = poller.advance(item, dependencies=self.deps(get_video=lambda *args, **kwargs: {'status': 'cancelled'}))['item']
        self.assertEqual((row.status, row.cost_cents, row.cost_basis, row.provider_usage),
                         ('cancelled', 285, cost_basis.CANCELLED_BILLING_UNCONFIRMED, {'taskIds': ['task-original']}))


class BillingResolverTests(TestCase):
    def setUp(self):
        self.now = executor.now_ms()

    def unconfirmed(self, **values):
        return generation(**{'status': 'failed', 'cost_cents': 285, 'cost_basis': cost_basis.BILLING_UNCONFIRMED,
                             'task_id': 'task-a', 'provider_usage': {'taskIds': ['task-a', 'task-b']}, **values})

    def run_pass(self, rows, tasks):
        asked = []
        def get_video(task_id, signal):
            asked.append(task_id)
            outcome = tasks[task_id]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        counts = cost_resolution.resolve_unconfirmed(now=self.now, signal=Cancellation(30000), select_rows=lambda now: rows,
                                                     get_video=get_video)
        return counts, asked

    def test_every_task_failed_settles_free(self):
        row = self.unconfirmed()
        failed = {'status': 'failed', 'providerStatus': 'failed'}
        counts, _ = self.run_pass([row], {'task-a': failed, 'task-b': failed})
        row.refresh_from_db()
        self.assertEqual(counts['settled'], 1)
        self.assertEqual((row.cost_cents, row.price_cents, row.cost_basis, row.cost_checked_at), (0, 0, cost_basis.NOT_BILLED, self.now))

    def test_a_succeeded_task_settles_at_its_tokens(self):
        row = self.unconfirmed()
        counts, _ = self.run_pass([row], {'task-a': {'status': 'succeeded', 'providerStatus': 'succeeded', 'completionTokens': 245025},
                                          'task-b': {'status': 'failed', 'providerStatus': 'failed'}})
        row.refresh_from_db()
        self.assertEqual((row.cost_cents, row.cost_basis, row.provider_usage),
                         (287, cost_basis.BILLED_FAILED, {'tokens': [245025], 'taskIds': ['task-a', 'task-b']}))

    def test_an_expired_or_running_task_leaves_the_row_for_later(self):
        for status, provider_status, outcome in (('failed', 'expired', 'unknown'), ('running', 'running', 'pending')):
            with self.subTest(provider_status=provider_status):
                row = self.unconfirmed()
                counts, _ = self.run_pass([row], {'task-a': {'status': 'failed', 'providerStatus': 'failed'},
                                                  'task-b': {'status': status, 'providerStatus': provider_status}})
                row.refresh_from_db()
                self.assertEqual(counts[outcome], 1)
                self.assertEqual((row.cost_cents, row.cost_basis, row.cost_checked_at), (285, cost_basis.BILLING_UNCONFIRMED, self.now))

    def test_a_row_that_may_have_been_a_best_of_is_never_settled_from_one_task(self):
        row = self.unconfirmed(provider_usage=None, reference_images=['image'])
        counts, asked = self.run_pass([row], {'task-a': {'status': 'failed', 'providerStatus': 'failed'}})
        row.refresh_from_db()
        self.assertEqual((counts['unknown'], asked, row.cost_basis), (1, [], cost_basis.BILLING_UNCONFIRMED))
        single = self.unconfirmed(provider_usage=None)
        self.assertEqual(cost_resolution.task_ids(single), ['task-a'])

    def test_a_provider_error_stops_the_pass(self):
        first, second = self.unconfirmed(task_id='task-x', provider_usage={'taskIds': ['task-x']}), self.unconfirmed()
        counts, asked = self.run_pass([first, second], {'task-x': ProviderError('overloaded', status=503)})
        self.assertEqual((counts['errors'], counts['checked'], asked), (1, 1, ['task-x']))

    def test_selection_is_bounded_by_age_and_recheck_interval(self):
        due = self.unconfirmed(created_at=self.now - HOUR)
        self.unconfirmed(created_at=self.now - cost_resolution.WINDOW_MS - 1)
        self.unconfirmed(cost_checked_at=self.now - HOUR + 1)
        self.unconfirmed(model='Seedream 5.5', kind='image')
        self.assertEqual([row.id for row in cost_resolution.select(self.now)], [due.id])


class CorrectionCommandTests(TestCase):
    def setUp(self):
        self.cutoff = executor.now_ms() - HOUR

    def run_command(self, *args):
        out = io.StringIO()
        call_command('reconcile_generation_costs', *args, *(() if '--revert' in args else ('--before', str(self.cutoff))), stdout=out)
        text = out.getvalue()
        return json.loads(text[text.index('{'):])

    def rows(self):
        old = {'created_at': self.cutoff - 1}
        made = {
            # 121 frames of 1920x1080 (245,025 tokens) were recorded at the 720p rate: 262.17 -> 262. At $11.70/M: 287.
            'seedance_1080p': generation(cost_cents=262, cost_basis=cost_basis.RECONCILED),
            # With a clip, 20 s of tokens at the old $6.40/M; at $7.00/M.
            'seedance_1080p_clip': generation(cost_cents=622, cost_basis=cost_basis.RECONCILED, reference_videos=['clip']),
            # A cost no whole number of frames gives.
            'seedance_1080p_odd': generation(cost_cents=263, cost_basis=cost_basis.RECONCILED),
            'seedance_best_of': generation(cost_cents=262, cost_basis=cost_basis.RECONCILED, reference_images=['image']),
            'seedance_720p': generation(resolution='720p', cost_cents=116, cost_basis=cost_basis.RECONCILED),
            # Base 2048x2048 and two 1024x1024 layers with one input, flat: (3 x 2000 + 800) / 1000 = 6.8 -> 7.
            'seedream_layers': generation(kind='image', model='Seedream 5.5', resolution='2K', aspect_ratio='1:1', duration=None,
                                          cost_cents=7, layers=[{'width': 1024, 'height': 1024}, {'width': 1024, 'height': 1024}]),
            'seedream_1k': generation(kind='image', model='Seedream 5.5', resolution='1K', aspect_ratio='1:1', duration=None, cost_cents=2),
            # The old per-second placeholder for Seedance 2.0 1080p 5 s: 8 x 2.46 x 5 = 98.4 -> 98.
            'seedance_20': generation(model='Seedance 2.0', cost_cents=98),
            'seedance_20_clip': generation(model='Seedance 2.0', cost_cents=98, reference_videos=['clip']),
            'refused': generation(status='failed', cost_cents=106, provider_responses=[
                {'provider': 'seedance', 'phase': 'create', 'httpStatus': 400, 'code': 'InvalidParameter'}]),
            'not_sent': generation(status='failed', cost_cents=106, error=NOT_SENT_MESSAGE),
            'task_failed': generation(status='failed', cost_cents=106, task_id='task-1', provider_status='failed'),
            'task_expired': generation(model='Seedance 2.0', status='failed', cost_cents=98, task_id='task-2', provider_status='expired'),
            'timeout': generation(status='failed', model='Seedream 5.5', kind='image', resolution='2K', duration=None, cost_cents=4,
                                  provider_responses=[{'provider': 'seedream', 'phase': 'create', 'httpStatus': 408}]),
        }
        for item in made.values():
            Generation.objects.filter(pk=item.pk).update(**old)
        # Rows the old code wrote after migration 0015 carry a margin and are still corrected; the first is also from before it.
        before_release(made['seedance_1080p'])
        # Written at the cutoff: the new code priced it, so it stays as it is even though it looks like an old 1080p row.
        made['after_release'] = generation(cost_cents=262, cost_basis=cost_basis.RECONCILED, created_at=self.cutoff)
        made['after_release_failed'] = generation(status='failed', cost_cents=106, error=NOT_SENT_MESSAGE, created_at=self.cutoff)
        return made

    def state(self, item):
        item.refresh_from_db()
        return item.cost_cents, item.cost_basis

    def test_dry_run_changes_nothing_and_apply_changes_only_exact_rows(self):
        made = self.rows()
        snapshot = {name: self.state(item) for name, item in made.items()}
        dry = self.run_command()
        self.assertEqual(dry['mode'], 'dry-run')
        self.assertEqual(dry['before'], self.cutoff)
        self.assertIsNone(dry['runId'])
        self.assertEqual({name: self.state(item) for name, item in made.items()}, snapshot)
        self.assertFalse(GenerationCostAdjustment.objects.exists())

        applied = self.run_command('--apply')
        self.assertEqual(applied['changed'], dry['changed'])
        self.assertEqual(applied['before'], self.cutoff)
        self.assertEqual(applied['changed'], {'seedance_25_1080p': 2, 'seedream_55_tiers': 1, 'not_billed': 3, 'billing_unconfirmed': 2})
        expected = {
            'seedance_1080p': (287, cost_basis.RECONCILED),
            'seedance_1080p_clip': (680, cost_basis.RECONCILED),
            'seedance_1080p_odd': (263, cost_basis.RECONCILED),
            'seedance_best_of': (262, cost_basis.RECONCILED),
            'seedance_720p': (116, cost_basis.RECONCILED),
            'seedream_layers': (8, cost_basis.ESTIMATED),   # 3.5 + 2.0 + 2.0 + 0.8 = 8.3
            'seedream_1k': (2, cost_basis.ESTIMATED),
            'seedance_20': (98, cost_basis.ESTIMATED),
            'seedance_20_clip': (98, cost_basis.ESTIMATED),
            'refused': (0, cost_basis.NOT_BILLED),
            'not_sent': (0, cost_basis.NOT_BILLED),
            'task_failed': (0, cost_basis.NOT_BILLED),
            'task_expired': (98, cost_basis.BILLING_UNCONFIRMED),
            'timeout': (4, cost_basis.BILLING_UNCONFIRMED),
            'after_release': (262, cost_basis.RECONCILED),
            'after_release_failed': (106, cost_basis.ESTIMATED),
        }
        self.assertEqual({name: self.state(item) for name, item in made.items()}, expected)
        self.assertEqual(applied['deltaCents'], {'seedance_25_1080p': 25 + 58, 'seedream_55_tiers': 1, 'not_billed': -318,
                                                 'billing_unconfirmed': 0})
        self.assertIn('seedance_25_1080p: no whole number of frames gives the stored cost', applied['skipped'])
        self.assertIn('seedance_25_1080p: may have been a best-of (its candidates were summed separately)', applied['skipped'])
        self.assertEqual(GenerationCostAdjustment.objects.get(generation_id=made['task_expired'].id).after,
                         {'cost_cents': 98, 'cost_basis': 'billing_unconfirmed', 'provider_usage': None})
        adjustment = GenerationCostAdjustment.objects.get(generation_id=made['seedance_1080p'].id)
        self.assertEqual((str(adjustment.run_id), adjustment.category, adjustment.before, adjustment.after),
                         (applied['runId'], 'seedance_25_1080p',
                          {'cost_cents': 262, 'cost_basis': 'reconciled', 'provider_usage': None},
                          {'cost_cents': 287, 'cost_basis': 'reconciled', 'provider_usage': None}))
        made['seedance_1080p'].refresh_from_db()
        self.assertEqual(made['seedance_1080p'].price_cents, 287, 'the trigger reprices a corrected row')
        made['seedance_1080p_clip'].refresh_from_db()
        self.assertEqual((made['seedance_1080p_clip'].price_margin_bps, made['seedance_1080p_clip'].price_cents), (0, 680))

        again = self.run_command('--apply')
        self.assertEqual(again['changed'], {}, 'a corrected row is never corrected twice')
        self.assertEqual(GenerationCostAdjustment.objects.count(), 8)

    def test_the_cutoff_is_required_and_never_in_the_future(self):
        for args in ((), ('--before', str(executor.now_ms() + HOUR)), ('--before', '0')):
            with self.assertRaisesMessage(CommandError, '--before needs the epoch ms'):
                call_command('reconcile_generation_costs', *args, '--apply', stdout=io.StringIO())

    def test_revert_restores_a_run_except_rows_changed_since(self):
        made = self.rows()
        run_id = self.run_command('--apply')['runId']
        Generation.objects.filter(pk=made['task_failed'].pk).update(cost_cents=5)
        # A row deleted since the run (its tombstone keeps the cost; the adjustment outlives it).
        GenerationCostAdjustment.objects.filter(generation_id=made['refused'].id).update(generation_id=uuid4())
        preview = self.run_command('--revert', run_id)
        self.assertEqual(preview['revert'], {'reverted': 6, 'changed since': 1, 'deleted': 1})
        self.assertEqual(self.state(made['seedance_1080p']), (287, cost_basis.RECONCILED), 'a revert without --apply changes nothing')
        self.assertEqual(self.run_command('--revert', run_id, '--apply')['revert'], preview['revert'])
        self.assertEqual(self.state(made['seedance_1080p']), (262, cost_basis.RECONCILED))
        self.assertEqual(self.state(made['not_sent']), (106, cost_basis.ESTIMATED))
        self.assertEqual(self.state(made['task_failed']), (5, cost_basis.NOT_BILLED))
        self.assertEqual(self.state(made['refused']), (0, cost_basis.NOT_BILLED))
        self.assertEqual(self.run_command()['changed']['not_billed'], 1, 'reverted rows can be corrected again')

    def test_old_rates_come_from_the_stored_pricing_rows(self):
        Pricing.objects.update_or_create(model='Seedance 2.5 · per-token', defaults={'unit_cost_cents': 1000, 'unit': 'per_million_tokens'})
        self.assertEqual(correction.old_rates()['Seedance 2.5 · per-token'], 1000)

    def test_frame_tokens_pin_one_count_per_size(self):
        low, high = correction.token_range(262, Fraction(1070))
        self.assertEqual(correction.frame_tokens(1920 * 1080, low, high), {245025})
        self.assertEqual(correction.frame_tokens(2206 * 946, *correction.token_range(101, Fraction(1070))), set())
