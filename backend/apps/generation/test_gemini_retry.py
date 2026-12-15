"""Real executor/transport regression tests for NB3's unbilled-only delayed retry contract."""
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch

from django.db import connections
from django.test import TransactionTestCase, override_settings
from apps.integrations.transport import HttpResult
from apps.media.storage import MemoryAdapter, StorageService
from testsupport.fake_providers import png_bytes, google_error
from . import test_provider_throttle as fixtures, failure_copy
from .models import Generation, GeminiImageAttempt
from .serialization import generation_item
from .services import coordinator, executor, gemini_retry, paid_guard
from .services.deadline import Cancellation
from .services.image_execution import Dependencies, execute_image


def success():
    return HttpResult(200, json.dumps({'candidates': [{'content': {'parts': [
        {'inlineData': {'mimeType': 'image/png', 'data': base64.b64encode(png_bytes()).decode()}}
    ]}}]}).encode())


class RetryTests(TransactionTestCase):
    def job(self, **values):
        return fixtures.GeminiThrottleTests.job(self, model='Nano Banana 3', **values)

    def image(self, item, **kwargs):
        deps = Dependencies()
        deps.assets, deps.pricing = [], []
        deps.storage = lambda: self.storage
        deps.assemble = Mock(return_value={'instruction': 'fixture', 'groups': []})
        return execute_image(item, dependencies=deps, **kwargs)

    def setUp(self):
        self.storage = StorageService(MemoryAdapter())

    def run_job(self, item, *, signal=None):
        return executor.process_generation(item.id, owner='worker', image_execute=self.image,
            heartbeat=False, env={'GOOGLE_API_KEY': 'fixture'}, signal=signal)

    def next_dispatch(self, item):
        item.refresh_from_db()
        # Advance the durable clock without actually sleeping or removing due-time checks.
        with patch('apps.generation.services.gemini_retry.now_ms', return_value=item.next_poll_at), patch(
                'apps.generation.services.admission.now_ms', return_value=item.next_poll_at), patch(
                'apps.generation.services.coordinator.now_ms', return_value=item.next_poll_at):
            return self.run_job(item)

    def test_four_429_answers_exhaust_three_retries_and_keep_the_busy_copy(self):
        item, sent = self.job(), []
        with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [fixtures.throttle(429) for _ in range(4)]), patch(
                'apps.generation.services.gemini_retry.random.uniform', return_value=500), patch(
                'apps.generation.services.gemini_retry.now_ms', return_value=executor.now_ms()):
            self.assertEqual(self.run_job(item)['kind'], 'retry_scheduled')
            for _ in range(2):
                self.assertEqual(self.next_dispatch(item)['kind'], 'retry_scheduled')
            self.assertEqual(self.next_dispatch(item)['kind'], 'failed')
        item.refresh_from_db()
        self.assertEqual(len(sent), 4)
        self.assertEqual(GeminiImageAttempt.objects.filter(generation=item, state='unbilled').count(), 4)
        attempts = list(GeminiImageAttempt.objects.filter(generation=item).order_by('number'))
        self.assertEqual([attempt.retry_at - attempt.created_at for attempt in attempts[:3]], [2500, 5500, 12500])
        self.assertEqual(len(item.provider_responses), 1)
        self.assertEqual(generation_item(item)['error'], failure_copy.BUSY + ' Provider code: RESOURCE_EXHAUSTED.')
        self.assertNotIn('may still have been accepted', item.error)
        self.assertIsNone(item.worker_lease_id)

    def test_503_then_success_is_also_retryable(self):
        item, sent = self.job(), []
        with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [fixtures.throttle(503), success()]):
            self.assertEqual(self.run_job(item)['kind'], 'retry_scheduled')
            self.assertEqual(self.next_dispatch(item)['kind'], 'succeeded')
        self.assertEqual(len(sent), 2)

    def test_mask_edit_retries_the_same_payload_and_saves_the_success(self):
        from apps.integrations.transport import HttpTransport
        self.storage.primary.put('references/base.png', png_bytes(), 'image/png', 'private')
        self.storage.primary.put('references/mask.png', png_bytes(), 'image/png', 'private')
        item = self.job(submission_input={'maskEdit': {
            'baseImage': '/api/media/references/base.png', 'mask': '/api/media/references/mask.png'}})
        with fixtures.paid_guarded({item.id: 'RESERVED'}, [], []), patch.object(HttpTransport, '_send',
                side_effect=[fixtures.throttle(429), success()]) as network:
            self.assertEqual(self.run_job(item)['kind'], 'retry_scheduled')
            self.assertEqual(self.next_dispatch(item)['kind'], 'succeeded')
        bodies = [call.kwargs['body'] for call in network.call_args_list]
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual([part['imageMetadata']['referenceType'] for part in bodies[0]['contents'][0]['parts'][:2]],
                         ['BASE_IMAGE', 'MASK'])

    def test_busy_then_billed_or_unknown_failure_counts_in_the_spend_window(self):
        from .services import admission
        for answer in (HttpResult(200, b'{"candidates": []}'), fixtures.throttle(500)):
            with self.subTest(status=answer.status):
                Generation.objects.all().delete()
                item, sent = self.job(), []
                with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [fixtures.throttle(429), answer]):
                    self.assertEqual(self.run_job(item)['kind'], 'retry_scheduled')
                    self.assertEqual(self.next_dispatch(item)['kind'], 'failed')
                item.refresh_from_db()
                self.assertNotIn('unbilled', item.provider_responses[0])
                waiting = self.job()
                self.assertEqual(admission.snapshot(waiting, now=executor.now_ms(), best_of=1)['window_rows'], 1)

    def test_nonretryable_provider_answers_and_billed_empty_200_are_never_retried(self):
        for status in (200, 400, 403, 408, 500, 504):
            with self.subTest(status=status):
                item, sent = self.job(), []
                answer = HttpResult(200, b'{"candidates": []}') if status == 200 else fixtures.throttle(status)
                with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [answer, success()]):
                    self.assertEqual(self.run_job(item)['kind'], 'failed')
                    self.assertEqual(self.run_job(item)['kind'], 'unclaimed')
                self.assertEqual(len(sent), 1)
                self.assertEqual(GeminiImageAttempt.objects.get(generation=item).state, 'answered')
                if status == 200:
                    item.refresh_from_db()
                    self.assertEqual(item.provider_responses[0]['code'], 'NO_CANDIDATES')

    def test_timeout_has_an_unknown_outcome_and_never_authorizes_a_retry(self):
        from apps.integrations.transport import HttpTransport
        item, sent = self.job(), []
        with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, []), patch.object(
                HttpTransport, '_send', side_effect=TimeoutError('fixture timeout')) as network:
            self.assertEqual(self.run_job(item)['kind'], 'failed')
            self.assertEqual(self.run_job(item)['kind'], 'unclaimed')
        self.assertEqual(network.call_count, 1)
        attempt = GeminiImageAttempt.objects.get(generation=item)
        self.assertEqual(attempt.state, 'unknown')
        self.assertIsNone(attempt.retry_at)

    def test_retryinfo_is_a_minimum_delay_even_above_the_old_sixty_second_parser_cap(self):
        item, sent = self.job(), []
        body = google_error(429)
        body['error']['details'] = [{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '120s'}]
        with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [fixtures.throttle(429, body)]):
            started = executor.now_ms()
            self.assertEqual(self.run_job(item)['kind'], 'retry_scheduled')
        item.refresh_from_db()
        self.assertGreaterEqual(item.next_poll_at - started, 120000)
        self.assertEqual(coordinator.select_due_generations(now=item.next_poll_at - 1), [])
        self.assertEqual([job.id for job in coordinator.select_due_generations(now=item.next_poll_at)], [item.id])

    def test_retry_that_does_not_fit_deadline_keeps_busy_failure_without_sleeping(self):
        item, sent = self.job(), []
        with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [fixtures.throttle(429)]), patch.object(
                Cancellation, 'wait', side_effect=AssertionError('a worker must not sleep')):
            self.assertEqual(self.run_job(item, signal=Cancellation(1000))['kind'], 'failed')
        item.refresh_from_db()
        self.assertIn('busy', generation_item(item)['error'])
        self.assertEqual(len(sent), 1)

    def test_job_deadline_survives_dispatch_and_expired_retry_does_not_post(self):
        item, sent = self.job(), []
        with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [fixtures.throttle(429), success()]):
            self.assertEqual(self.run_job(item)['kind'], 'retry_scheduled')
            attempt = GeminiImageAttempt.objects.get(generation=item)
            GeminiImageAttempt.objects.filter(pk=attempt.id).update(deadline_at=executor.now_ms() - 1)
            Generation.objects.filter(pk=item.id).update(next_poll_at=0)
            self.assertEqual(self.run_job(item)['kind'], 'failed')
        self.assertEqual(len(sent), 1)
        item.refresh_from_db()
        self.assertIn('busy', generation_item(item)['error'])

    def test_retry_keeps_the_initial_deadline_and_records_both_answers(self):
        item, sent = self.job(), []
        with fixtures.paid_guarded({item.id: 'RESERVED'}, sent, [fixtures.throttle(429), success()]):
            self.run_job(item)
            self.next_dispatch(item)
        attempts = list(GeminiImageAttempt.objects.filter(generation=item).order_by('number'))
        self.assertEqual([attempt.state for attempt in attempts], ['unbilled', 'answered'])
        self.assertEqual(attempts[0].deadline_at, attempts[1].deadline_at)
        self.assertEqual([attempt.response['httpStatus'] for attempt in attempts], [429, 200])
        item.refresh_from_db()
        self.assertEqual([record['httpStatus'] for record in item.provider_responses], [200])

    def test_atomic_post_fence_refuses_a_concurrent_second_post(self):
        from apps.generation import provider_errors
        from apps.integrations.transport import HttpTransport, ProviderError
        from .providers import gemini
        item = self.job(status='running', worker_lease_id='worker', worker_lease_until=executor.now_ms() + 60000)
        first = gemini_retry.begin(item, 'worker', Cancellation())
        with gemini_retry.execution(first):
            gemini_retry.submitting()
            gemini_retry.answered(provider_errors.capture('gemini', phase='create', status=429, unbilled=True), 429)
            due = gemini_retry.schedule(first, ProviderError('busy'), Cancellation())
        with patch('apps.generation.services.gemini_retry.now_ms', return_value=due):
            attempt = gemini_retry.begin(item, 'worker', Cancellation())
        barrier = Barrier(2)
        def send(item):
            barrier.wait(timeout=5)
            return gemini.generate_image({'modelDisplay': item.model, 'assembled': {'instruction': 'fixture', 'groups': []}},
                                         env={'GOOGLE_API_KEY': 'fixture'})
        def post():
            try:
                with gemini_retry.execution(attempt):
                    try:
                        paid_guard.execute(send, item)
                        return 'allowed'
                    except ValueError:
                        return 'refused'
            finally:
                paid_guard.STATE.active = None
                connections.close_all()
        with override_settings(VEEVEE_PAID_GUARD=fixtures.UNLIMITED), patch.object(
                HttpTransport, '_send', return_value=success()) as network, ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(lambda _: post(), range(2))), ['allowed', 'refused'])
        self.assertEqual(network.call_count, 1)
        self.assertEqual(GeminiImageAttempt.objects.get(pk=attempt.id).state, 'answered')

    def test_recorded_unbilled_proof_is_required_to_claim_another_attempt(self):
        for state in ('claimed', 'submitting', 'answered', 'unknown', 'unbilled'):
            with self.subTest(state=state):
                item = self.job(status='running', worker_lease_id='worker', worker_lease_until=executor.now_ms() + 60000)
                attempt = gemini_retry.begin(item, 'worker', Cancellation())
                GeminiImageAttempt.objects.filter(pk=attempt.id).update(state=state)
                with self.assertRaisesRegex(ValueError, 'no proven unbilled'):
                    gemini_retry.begin(item, 'worker', Cancellation())

    def test_unbilled_retries_also_work_when_the_optional_paid_guard_is_disabled(self):
        from django.test import override_settings
        from apps.integrations.transport import HttpTransport
        item = self.job()
        with override_settings(VEEVEE_PAID_GUARD=None), patch.object(HttpTransport, '_send',
                side_effect=[fixtures.throttle(429), success()]) as network:
            self.assertEqual(self.run_job(item)['kind'], 'retry_scheduled')
            self.assertEqual(self.next_dispatch(item)['kind'], 'succeeded')
        self.assertEqual(network.call_count, 2)

    def test_delayed_nb3_rows_do_not_reserve_admission_slots_ahead_of_ready_work(self):
        from uuid import uuid4
        from .services import admission
        actor, now = uuid4(), executor.now_ms()
        for _ in range(10):
            self.job(user_id=actor, next_poll_at=now + 60000, created_at=now - 1000)
        ready = fixtures.GeminiThrottleTests.job(self, model='Nano Banana Pro', user_id=actor)
        current = admission.snapshot(ready, now=now, best_of=1)
        self.assertEqual(current['older'], 0)
        self.assertTrue(current['user_eligible'])
        self.assertIsNotNone(admission.admit_job(ready.id, now=now))


class MigrationTests(TransactionTestCase):
    def test_upgrade_preserves_old_jobs_and_adds_the_attempt_journal_and_policy(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from uuid import uuid4
        migration = MigrationExecutor(connection)
        final = migration.loader.graph.leaf_nodes()
        previous = [node for node in final if node[0] != 'generation'] + [('generation', '0016_generation_price_credit')]
        identifier = uuid4()
        try:
            migration.migrate(previous)
            old = migration.loader.project_state(previous).apps.get_model('generation', 'Generation')
            old.objects.create(id=identifier, kind='image', status='queued', prompt='fixture', model='Nano Banana 3',
                aspect_ratio='1:1', cost_cents=8, created_at=1, updated_at=2)
            before = old.objects.filter(pk=identifier).values().get()
            migration = MigrationExecutor(connection)
            self.assertEqual([(entry.app_label, entry.name) for entry, _ in migration.migration_plan(final)],
                             [('generation', '0017_gemini_image_attempt')])
            migration.migrate(final)
            self.assertEqual(Generation.objects.filter(pk=identifier).values().get(), before)
            self.assertEqual(GeminiImageAttempt.objects.count(), 0)
            with connection.cursor() as cursor:
                cursor.execute("SELECT relrowsecurity FROM pg_class WHERE oid='gemini_image_attempts'::regclass")
                self.assertTrue(cursor.fetchone()[0])
                cursor.execute("SELECT policyname FROM pg_policies WHERE tablename='gemini_image_attempts'")
                self.assertEqual(cursor.fetchall(), [('gemini_attempt_generation_access',)])
        finally:
            MigrationExecutor(connection).migrate(final)

    def test_runtime_grants_allow_worker_fences_but_do_not_give_the_api_retry_authority(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        migration = MigrationExecutor(connection)
        final = migration.loader.graph.leaf_nodes()
        previous = [node for node in final if node[0] != 'generation'] + [('generation', '0016_generation_price_credit')]
        roles = ['goal4_green_preview_worker', 'goal4_green_preview_api', 'goal4_green_history_writer']
        created = []
        try:
            migration.migrate(previous)
            with connection.cursor() as cursor:
                for role in roles:
                    cursor.execute(f'CREATE ROLE {role} NOLOGIN')
                    created.append(role)
            MigrationExecutor(connection).migrate(final)
            with connection.cursor() as cursor:
                for role, allowed in zip(roles, ({'SELECT', 'INSERT', 'UPDATE', 'DELETE'}, {'SELECT', 'DELETE'}, {'SELECT'})):
                    for permission in ('SELECT', 'INSERT', 'UPDATE', 'DELETE'):
                        cursor.execute('SELECT has_table_privilege(%s, %s, %s)', [role, 'gemini_image_attempts', permission])
                        self.assertEqual(cursor.fetchone()[0], permission in allowed, (role, permission))
        finally:
            MigrationExecutor(connection).migrate(final)
            with connection.cursor() as cursor:
                for role in created:
                    cursor.execute(f'DROP OWNED BY {role}')
                    cursor.execute(f'DROP ROLE {role}')
