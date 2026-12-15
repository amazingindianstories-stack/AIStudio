"""Nano Banana 3 retries an unbilled busy answer in place, inside its one paid claim, through the real executor and guard."""
import base64
import json
import time
from unittest.mock import Mock, patch

from django.test import TransactionTestCase, override_settings
from apps.integrations.transport import HttpResult, HttpTransport, admit_request
from apps.media.storage import MemoryAdapter, StorageService
from testsupport.fake_providers import png_bytes, google_error
from . import cost_basis, test_provider_throttle as fixtures, failure_copy
from .models import Generation
from .providers import gemini
from .serialization import generation_item
from .services import admission, executor, paid_guard
from .services.deadline import Cancellation
from .services.image_execution import Dependencies, execute_image


def success():
    return HttpResult(200, json.dumps({'candidates': [{'content': {'parts': [
        {'inlineData': {'mimeType': 'image/png', 'data': base64.b64encode(png_bytes()).decode()}}
    ]}}]}).encode())


def retry_info(status, seconds):
    body = google_error(status)
    body['error']['details'] = [{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': f'{seconds}s'}]
    return fixtures.throttle(status, body)


class RetryTests(TransactionTestCase):
    def setUp(self):
        self.storage = StorageService(MemoryAdapter())
        self.waits = []
        waiting = patch.object(Cancellation, 'wait', lambda signal, milliseconds: self.waits.append(milliseconds))
        jitter = patch('apps.generation.providers.gemini.random.uniform', return_value=0.1)
        waiting.start(), jitter.start()
        self.addCleanup(waiting.stop)
        self.addCleanup(jitter.stop)

    def job(self, model='Nano Banana 3', **values):
        return fixtures.GeminiThrottleTests.job(self, model=model, **values)

    def image(self, item, **kwargs):
        deps = Dependencies()
        deps.assets, deps.pricing = [], []
        deps.storage = lambda: self.storage
        deps.assemble = Mock(return_value={'instruction': 'fixture', 'groups': []})
        return execute_image(item, dependencies=deps, **kwargs)

    def run_job(self, item, *, signal=None):
        outcome = executor.process_generation(item.id, owner='worker', image_execute=self.image,
            heartbeat=False, env={'GOOGLE_API_KEY': 'fixture'}, signal=signal)
        item.refresh_from_db()
        return outcome

    def guarded(self, item, responses):
        sent, ledger = [], {item.id: 'RESERVED'}
        return sent, ledger, fixtures.paid_guarded(ledger, sent, responses)

    def test_busy_then_success_stores_the_image_in_the_same_running_claim(self):
        for status in (429, 503):
            with self.subTest(status=status):
                self.waits.clear()
                item = self.job()
                sent, ledger, guard = self.guarded(item, [fixtures.throttle(status), success()])
                with guard:
                    outcome = self.run_job(item)
                self.assertEqual((outcome['kind'], item.status), ('succeeded', 'succeeded'))
                self.assertTrue(item.url.startswith('/api/media/'))
                self.assertEqual(len(sent), 2)
                self.assertEqual(ledger[item.id], 'SUBMITTING')
                self.assertEqual(self.waits, [2200])
                self.assertIsNone(item.worker_lease_id)

    def test_four_busy_answers_exhaust_three_retries_and_keep_the_unbilled_busy_failure(self):
        item = self.job()
        sent, ledger, guard = self.guarded(item, [fixtures.throttle(429) for _ in range(4)])
        with guard:
            self.assertEqual(self.run_job(item)['kind'], 'failed')
        self.assertEqual(len(sent), 4)
        self.assertEqual(self.waits, [2200, 5500, 13200])
        self.assertEqual(generation_item(item)['error'], failure_copy.BUSY + ' Provider code: RESOURCE_EXHAUSTED.')
        self.assertNotIn('may still have been accepted', item.error)
        (record,) = item.provider_responses
        self.assertEqual((record['httpStatus'], record['unbilled']), (429, True))
        waiting = self.job()
        self.assertEqual(admission.snapshot(waiting, now=executor.now_ms(), best_of=1)['window_rows'], 0)

    def test_billed_or_unknown_answers_are_never_retried(self):
        answers = {'empty 200': HttpResult(200, b'{"candidates": []}'),
                   **{str(status): fixtures.throttle(status) for status in (400, 403, 408, 500, 504)}}
        for name, answer in answers.items():
            with self.subTest(answer=name):
                self.waits.clear()
                item = self.job()
                sent, _, guard = self.guarded(item, [answer, success()])
                with guard:
                    self.assertEqual(self.run_job(item)['kind'], 'failed')
                self.assertEqual(len(sent), 1)
                self.assertEqual(self.waits, [])
                self.assertNotIn('unbilled', item.provider_responses[0])

    def test_busy_then_billed_failure_reports_the_billed_outcome(self):
        item = self.job()
        sent, _, guard = self.guarded(item, [fixtures.throttle(429), fixtures.throttle(500)])
        with guard:
            self.assertEqual(self.run_job(item)['kind'], 'failed')
        self.assertEqual(len(sent), 2)
        self.assertEqual(item.provider_responses[0]['httpStatus'], 500)
        self.assertFalse(any(record.get('unbilled') for record in item.provider_responses))
        waiting = self.job()
        self.assertEqual(admission.snapshot(waiting, now=executor.now_ms(), best_of=1)['window_rows'], 1)

    def retry_raises(self, failure):
        item = self.job()
        answers = [fixtures.throttle(429), failure, success()]
        def on_wire(*args, signal=None, **kwargs):
            admit_request(signal)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with fixtures.paid_guarded({item.id: 'RESERVED'}, [], []), patch.object(
                HttpTransport, '_send', side_effect=on_wire) as network:
            self.assertEqual(self.run_job(item)['kind'], 'failed')
        self.assertEqual(network.call_count, 2)
        return item

    def test_lost_answer_is_unknown_and_never_retried(self):
        item = self.retry_raises(TimeoutError('fixture timeout'))
        self.assertIn('may still have been accepted', item.error)
        self.assertEqual(item.cost_basis, cost_basis.BILLING_UNCONFIRMED)

    def test_a_retry_that_provably_never_reached_the_provider_keeps_the_unbilled_busy_failure(self):
        from apps.integrations.transport import ProviderError
        for failure in (ProviderError('Provider DNS deadline exceeded.', code='request_deadline', may_have_submitted=False),
                        ProviderError('Provider DNS lookup failed.', code='dns_failed', may_have_submitted=False),
                        ProviderError('Provider connection could not be established.', code='connect_failed',
                                      may_have_submitted=False)):
            with self.subTest(code=failure.code):
                item = self.retry_raises(failure)
                self.assertEqual(generation_item(item)['error'], failure_copy.BUSY + ' Provider code: RESOURCE_EXHAUSTED.')
                self.assertNotEqual(item.cost_basis, cost_basis.BILLING_UNCONFIRMED)
                (record,) = item.provider_responses
                self.assertEqual((record['httpStatus'], record['unbilled']), (429, True))
                waiting = self.job()
                self.assertEqual(admission.snapshot(waiting, now=executor.now_ms(), best_of=1)['window_rows'], 0)
                Generation.objects.all().delete()

    def test_retryinfo_is_a_minimum_delay_and_a_longer_one_ends_the_retries(self):
        item = self.job()
        sent, _, guard = self.guarded(item, [retry_info(429, 9), success()])
        with guard:
            self.assertEqual(self.run_job(item)['kind'], 'succeeded')
        self.assertEqual((len(sent), self.waits), (2, [9000]))
        self.waits.clear()
        item = self.job()
        sent, _, guard = self.guarded(item, [retry_info(429, 30), success()])
        with guard:
            self.assertEqual(self.run_job(item)['kind'], 'failed')
        self.assertEqual((len(sent), self.waits), (1, []))
        self.assertIn('busy', generation_item(item)['error'])

    def test_a_retry_that_does_not_fit_the_job_deadline_is_not_attempted(self):
        item = self.job()
        sent, _, guard = self.guarded(item, [fixtures.throttle(429), success()])
        with guard:
            self.assertEqual(self.run_job(item, signal=Cancellation(2000))['kind'], 'failed')
        self.assertEqual((len(sent), self.waits), (1, []))
        self.assertIn('busy', generation_item(item)['error'])

    def stopped_worker(self, stop_on):
        """A real worker signal whose stop arrives at ``stop_on``: 'answer' (the first busy answer) or 'retry' (the
        paid-guard check of the retry POST, before it goes on the wire)."""
        from threading import Event
        from .worker import WorkerCancellation
        item, stop = self.job(), Event()
        sent, _, guard = self.guarded(item, [fixtures.throttle(429), success()])
        check, ticket = paid_guard.check_request, paid_guard.unbilled_answer
        def checked(*args):
            check(*args)
            if stop_on == 'retry' and len(sent) == 1:
                stop.set()
        def answered(record):
            granted = ticket(record)
            if stop_on == 'answer':
                stop.set()
            return granted
        with guard, patch.object(paid_guard, 'check_request', checked), patch.object(
                paid_guard, 'unbilled_answer', answered), patch.object(gemini, 'BUSY_RETRY_BACKOFF_MS', (200, 200, 200)):
            started = time.monotonic()
            outcome = self.run_job(item, signal=WorkerCancellation(stop))
        return item, outcome, sent, time.monotonic() - started

    def test_a_worker_stop_during_the_wait_or_before_the_retry_is_sent_keeps_the_unbilled_busy_failure(self):
        for stop_on in ('answer', 'retry'):
            with self.subTest(stop_on=stop_on):
                item, outcome, sent, elapsed = self.stopped_worker(stop_on)
                self.assertEqual((outcome['kind'], len(sent)), ('failed', 1))
                self.assertLess(elapsed, 5, 'nothing is in flight, so the stop is not held for the drain')
                self.assertEqual(generation_item(item)['error'], failure_copy.BUSY + ' Provider code: RESOURCE_EXHAUSTED.')
                self.assertNotIn('may still have been accepted', item.error)
                self.assertNotEqual(item.cost_basis, cost_basis.BILLING_UNCONFIRMED)
                (record,) = item.provider_responses
                self.assertEqual((record['httpStatus'], record['unbilled']), (429, True))

    def test_a_worker_stop_during_a_best_of_retry_keeps_the_billed_candidate_and_the_drain(self):
        from threading import Event
        from .worker import WorkerCancellation
        item, stop = self.job(), Event()
        answers = [success(), fixtures.throttle(429)]
        def on_wire(*args, signal=None, **kwargs):
            admit_request(signal)
            answer = answers.pop(0)
            if not answers:
                stop.set()
            return answer
        def image(job, **kwargs):
            deps = Dependencies()
            deps.assets, deps.pricing = [], []
            deps.storage = lambda: self.storage
            deps.assemble = Mock(return_value={'instruction': 'fixture', 'groups': [],
                                               'judgeFace': {'mimeType': 'image/png', 'data': 'face'}})
            deps.judge_identity = Mock(return_value=0.9)
            return execute_image(job, dependencies=deps, **kwargs)
        with override_settings(VEEVEE_PAID_GUARD=None), patch.object(HttpTransport, '_send', side_effect=on_wire) as network, \
                patch.object(gemini, 'BUSY_RETRY_BACKOFF_MS', (200, 200, 200)):
            outcome = executor.process_generation(item.id, owner='worker', image_execute=image, heartbeat=False,
                                                  env={'GOOGLE_API_KEY': 'fixture'}, signal=WorkerCancellation(stop))
        item.refresh_from_db()
        self.assertEqual((outcome['kind'], item.status), ('succeeded', 'succeeded'))
        self.assertEqual(network.call_count, 3, 'the stop refuses the retry before it goes on the wire')
        self.assertTrue(item.url.startswith('/api/media/'))

    def test_a_worker_stop_during_the_first_best_of_candidate_wait_keeps_the_unbilled_busy_failure(self):
        from threading import Event
        from .worker import WorkerCancellation
        item, stop = self.job(), Event()
        def on_wire(*args, signal=None, **kwargs):
            admit_request(signal)
            stop.set()
            return fixtures.throttle(429)
        def image(job, **kwargs):
            deps = Dependencies()
            deps.assets, deps.pricing = [], []
            deps.storage = lambda: self.storage
            deps.assemble = Mock(return_value={'instruction': 'fixture', 'groups': [],
                                               'judgeFace': {'mimeType': 'image/png', 'data': 'face'}})
            deps.judge_identity = Mock(return_value=0.9)
            return execute_image(job, dependencies=deps, **kwargs)
        with override_settings(VEEVEE_PAID_GUARD=None), patch.object(HttpTransport, '_send', side_effect=on_wire) as network, \
                patch.object(gemini, 'BUSY_RETRY_BACKOFF_MS', (200, 200, 200)):
            outcome = executor.process_generation(item.id, owner='worker', image_execute=image, heartbeat=False,
                                                  env={'GOOGLE_API_KEY': 'fixture'}, signal=WorkerCancellation(stop))
        item.refresh_from_db()
        self.assertEqual((outcome['kind'], network.call_count), ('failed', 1))
        self.assertEqual(generation_item(item)['error'], failure_copy.BUSY + ' Provider code: RESOURCE_EXHAUSTED.')
        self.assertNotIn('may still have been accepted', item.error)
        self.assertNotEqual(item.cost_basis, cost_basis.BILLING_UNCONFIRMED)
        (record,) = item.provider_responses
        self.assertEqual((record['httpStatus'], record['unbilled']), (429, True))

    def test_other_gemini_models_still_fail_fast(self):
        item = self.job(model='Nano Banana Pro')
        sent, _, guard = self.guarded(item, [fixtures.throttle(429), success()])
        with guard:
            self.assertEqual(self.run_job(item)['kind'], 'failed')
        self.assertEqual((len(sent), self.waits), (1, []))

    def test_mask_edit_retries_the_same_payload_and_saves_the_success(self):
        self.storage.primary.put('references/base.png', png_bytes(), 'image/png', 'private')
        self.storage.primary.put('references/mask.png', png_bytes(), 'image/png', 'private')
        item = self.job(submission_input={'maskEdit': {
            'baseImage': '/api/media/references/base.png', 'mask': '/api/media/references/mask.png'}})
        with fixtures.paid_guarded({item.id: 'RESERVED'}, [], []), patch.object(HttpTransport, '_send',
                side_effect=[fixtures.throttle(429), success()]) as network:
            self.assertEqual(self.run_job(item)['kind'], 'succeeded')
        bodies = [call.kwargs['body'] for call in network.call_args_list]
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual([part['imageMetadata']['referenceType'] for part in bodies[0]['contents'][0]['parts'][:2]],
                         ['BASE_IMAGE', 'MASK'])

    def test_unbilled_retries_also_work_when_the_optional_paid_guard_is_disabled(self):
        item = self.job()
        with override_settings(VEEVEE_PAID_GUARD=None), patch.object(HttpTransport, '_send',
                side_effect=[fixtures.throttle(429), success()]) as network:
            self.assertEqual(self.run_job(item)['kind'], 'succeeded')
        self.assertEqual(network.call_count, 2)


class SessionRetryTests(TransactionTestCase):
    """The default NB3 path: the Interactions create POST retries the same way; its poll never does."""
    setUp = RetryTests.setUp
    image = RetryTests.image
    run_job = RetryTests.run_job
    guarded = RetryTests.guarded

    def job(self, **values):
        return fixtures.GeminiThrottleTests.job(self, model='Nano Banana 3', submission_input={'interactionSession': True},
                                                **values)

    def run_session(self, item, responses):
        from .providers import omni
        sent, ledger, guard = self.guarded(item, responses)
        with patch.dict('os.environ', {'GCP_PROJECT_ID': 'fixture'}), guard, patch.object(
                omni, 'authentication', lambda env: (omni.build_endpoint(), {})):
            outcome = self.run_job(item)
        return outcome, [method for method, _ in sent], ledger

    def accepted(self):
        return HttpResult(200, json.dumps({'id': 'turn-one', 'created': '2026-12-14T12:00:00Z'}).encode())

    def completed(self):
        return HttpResult(200, json.dumps({'status': 'completed', 'steps': [{'type': 'model_output', 'content': [
            {'type': 'image', 'mime_type': 'image/png', 'data': base64.b64encode(png_bytes()).decode()}]}]}).encode())

    def test_busy_create_then_success_stores_the_image_in_the_same_running_claim(self):
        for status in (429, 503):
            with self.subTest(status=status):
                self.waits.clear()
                item = self.job()
                outcome, methods, ledger = self.run_session(item, [fixtures.throttle(status), self.accepted(), self.completed()])
                self.assertEqual((outcome['kind'], item.status, item.task_id), ('succeeded', 'succeeded', 'turn-one'))
                self.assertEqual(methods, ['POST', 'POST', 'GET'])
                self.assertEqual(ledger[item.id], 'SUBMITTING')
                self.assertEqual(self.waits, [2200])

    def test_four_busy_creates_exhaust_three_retries_and_keep_the_unbilled_busy_failure(self):
        item = self.job()
        outcome, methods, _ = self.run_session(item, [fixtures.throttle(429) for _ in range(4)])
        self.assertEqual((outcome['kind'], methods), ('failed', ['POST'] * 4))
        self.assertEqual(self.waits, [2200, 5500, 13200])
        self.assertEqual(generation_item(item)['error'], failure_copy.BUSY + ' Provider code: RESOURCE_EXHAUSTED.')
        self.assertNotIn('may still have been accepted', item.error)
        (record,) = item.provider_responses
        self.assertEqual((record['httpStatus'], record['unbilled']), (429, True))

    def test_billed_or_unknown_create_answers_are_never_retried(self):
        answers = {'200 without receipt': HttpResult(200, b'{}'),
                   **{str(status): fixtures.throttle(status) for status in (400, 500, 504)}}
        for name, answer in answers.items():
            with self.subTest(answer=name):
                self.waits.clear()
                item = self.job()
                outcome, methods, _ = self.run_session(item, [answer, self.accepted(), self.completed()])
                self.assertEqual((outcome['kind'], methods, self.waits), ('failed', ['POST'], []))
                self.assertFalse(any(record.get('unbilled') for record in item.provider_responses or []))


class GuardTicketTests(TransactionTestCase):
    """Only a recorded unbilled answer to the POST in flight permits one more POST in the same claim."""
    def post(self, item):
        from urllib.parse import urlparse
        url = gemini.endpoint(item.model)
        return HttpTransport(allowed_hosts=[urlparse(url).hostname]).request('POST', url, body={'contents': []})

    def busy(self, **values):
        from apps.generation import provider_errors
        record = provider_errors.capture('gemini', phase='create', status=429)
        return {**record, 'unbilled': True, **values}

    def claimed(self, item, steps):
        ledger = {item.id: 'RESERVED'}
        with fixtures.paid_guarded(ledger, [], [fixtures.throttle(429) for _ in range(6)]):
            return paid_guard.execute(lambda job: steps(job), item), ledger

    def test_a_second_post_while_one_is_in_flight_is_refused(self):
        item = fixtures.GeminiThrottleTests.job(self, model='Nano Banana 3')
        def steps(job):
            self.post(job)
            with self.assertRaisesRegex(RuntimeError, 'No paid submission retry'):
                self.post(job)
            return 'done'
        self.assertEqual(self.claimed(item, steps)[0], 'done')

    def test_each_unbilled_answer_permits_exactly_one_more_post_up_to_three(self):
        item = fixtures.GeminiThrottleTests.job(self, model='Nano Banana 3')
        def steps(job):
            self.post(job)
            for _ in range(3):
                self.assertTrue(paid_guard.unbilled_answer(self.busy()))
                self.assertFalse(paid_guard.unbilled_answer(self.busy()), 'one answer, one ticket')
                self.post(job)
            self.assertFalse(paid_guard.unbilled_answer(self.busy()))
            with self.assertRaisesRegex(RuntimeError, 'No paid submission retry'):
                self.post(job)
            return 'done'
        self.assertEqual(self.claimed(item, steps), ('done', {item.id: 'SUBMITTING'}))

    def test_billed_records_other_models_and_unposted_claims_get_no_ticket(self):
        item = fixtures.GeminiThrottleTests.job(self, model='Nano Banana 3')
        def steps(job):
            self.assertFalse(paid_guard.unbilled_answer(self.busy()), 'nothing posted yet')
            self.post(job)
            for record in (self.busy(unbilled=False), self.busy(httpStatus=500), self.busy(phase='poll'), None):
                self.assertFalse(paid_guard.unbilled_answer(record))
            return 'done'
        self.claimed(item, steps)
        other = fixtures.GeminiThrottleTests.job(self, model='Nano Banana Pro')
        def pro(job):
            self.post(job)
            self.assertFalse(paid_guard.unbilled_answer(self.busy()))
        self.claimed(other, pro)
        with override_settings(VEEVEE_PAID_GUARD=fixtures.UNLIMITED):
            self.assertFalse(paid_guard.unbilled_answer(self.busy()), 'no active claim')
