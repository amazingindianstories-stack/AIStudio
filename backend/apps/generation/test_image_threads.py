import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from django.test import TransactionTestCase, SimpleTestCase, override_settings
from apps.authentication.models import User
from apps.common.leases import now_ms
from apps.generation.models import Generation, DeletedGenerationCost
from apps.generation.providers import nb3_interactions as provider
from apps.generation.services import image_threads, submission, paid_guard
from apps.integrations.transport import HttpResult, ProviderError
from .test_provider_adapters import ScriptedTransport


class InteractionAdapterTests(SimpleTestCase):
    def payload(self, options=None, **extra):
        return provider.build_payload({'assembled': {'groups': [], 'instruction': 'Make it blue'},
            'modelDisplay': 'Nano Banana 3', 'imageSize': '8K', 'aspectRatio': '4:5', 'options': options or {}, **extra}, {})

    def test_chain_repeats_controls_and_stores_background_interaction(self):
        body = self.payload({'thinkingLevel': 'HIGH', 'includeThoughts': True, 'background': 'transparent'}, previousInteractionId='previous')
        self.assertEqual(body['previous_interaction_id'], 'previous')
        self.assertEqual(body['response_format'], [{'type': 'image', 'delivery': 'inline', 'aspect_ratio': '4:5',
            'image_size': '8K', 'background': 'transparent', 'mime_type': 'image/png'}])
        self.assertEqual(body['generation_config'], {'thinking_level': 'high', 'thinking_summaries': 'auto'})
        self.assertTrue(body['store'])
        self.assertTrue(body['background'])
        self.assertEqual(body['input'][0]['content'], [{'type': 'text', 'text': 'Make it blue'}])

    def test_custom_dimensions_omit_preset_and_aspect(self):
        body = self.payload({'dimensions': {'width': 1920, 'height': 1080}})
        self.assertNotIn('aspect_ratio', body['response_format'][0])
        self.assertNotIn('image_size', body['response_format'][0])
        self.assertEqual(body['generation_config']['image_config']['image_size'], '1920x1080')

    def test_result_uses_current_turn_not_ancestor_images(self):
        result = provider.image_result({'steps': [
            {'type': 'model_output', 'content': [{'type': 'image', 'data': 'old'}]},
            {'type': 'user_input', 'content': [{'type': 'image', 'data': 'input'}]},
            {'type': 'model_output', 'content': [{'type': 'text', 'text': 'New'}, {'type': 'image', 'data': 'new'}]}]})
        self.assertEqual(result['base64'], 'new')
        self.assertEqual(result['text'], 'New')

    def test_oversized_chained_retrieval_is_terminal_with_a_clear_failure(self):
        class Oversized:
            def request(self, *args, **kwargs):
                raise ProviderError('Provider response exceeds the configured limit.', code='response_too_large')
        with patch('apps.generation.providers.omni.authentication', return_value=('https://aiplatform.googleapis.com/v1beta1/projects/fixture/locations/global/interactions', {})):
            with self.assertRaises(ProviderError) as error:
                provider.retrieve('deep-turn', transport=Oversized())
        self.assertIs(error.exception.terminal, True)
        self.assertEqual(str(error.exception), 'This image session grew too large to retrieve. Generate a new image to continue.')

    def test_lifecycle_uses_exact_receipt_and_missing_delete_is_success(self):
        transport = ScriptedTransport(HttpResult(200, b'{"id":"abc","status":"completed"}'),
            HttpResult(200, b'{"status":"cancelled"}'), HttpResult(404, b'{}'))
        with patch('apps.generation.providers.omni.authentication', return_value=('https://aiplatform.googleapis.com/v1beta1/projects/fixture/locations/global/interactions', {})):
            retrieved = provider.retrieve('abc', transport=transport)
            self.assertEqual((retrieved['id'], retrieved['responseBytes']), ('abc', len(b'{"id":"abc","status":"completed"}')))
            provider.cancel('abc', transport=transport)
            provider.delete('abc', transport=transport)
        self.assertEqual([call[0][0] for call in transport.calls], ['GET', 'POST', 'DELETE'])
        self.assertTrue(transport.calls[1][0][1].endswith('/abc/cancel'))
        self.assertIsNone(transport.calls[1][1]['body'])


@override_settings(VEEVEE_PAID_GUARD=None)
class ImageThreadTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create(id=uuid.uuid4(), email='thread@example.test', name='Thread', role='admin',
                                        password_hash='x', password_salt='y', created_at=1)
        self.now = now_ms()
        identifier = uuid.uuid4()
        self.root = Generation.objects.create(id=identifier, image_thread_id=identifier, kind='image', status='succeeded',
            prompt='A teapot', model='Nano Banana 3', aspect_ratio='4:5', resolution='2K', user_id=self.user.id,
            cost_cents=6, task_id='turn-one', interaction_expires_at=self.now + provider.TTL_MS,
            submission_input={'interactionSession': True, 'generationOptions': {'thinkingLevel': 'HIGH', 'background': 'transparent'}},
            created_at=self.now, updated_at=self.now)

    def test_followup_is_new_priced_generation_with_inherited_controls(self):
        with patch('apps.generation.services.submission.submit_generation', return_value={'id': 'new'}) as submit:
            image_threads.followup(self.user, str(self.root.id), 'Make it blue', idempotency_key='follow-up-key')
        args, kwargs = submit.call_args
        self.assertEqual(args[:2], (self.user, 'image'))
        self.assertEqual(args[2], {'imageParentId': str(self.root.id), 'model': 'Nano Banana 3', 'prompt': 'Make it blue', 'aspectRatio': '4:5', 'resolution': '2K',
            'projectId': None, 'folderId': None, 'imageGenerationOptions': {'thinkingLevel': 'HIGH', 'background': 'transparent'}})
        self.assertEqual(kwargs['thread_parent'].id, self.root.id)
        self.assertEqual(kwargs['idempotency_key'], 'follow-up-key')

    def test_foreign_actor_cannot_read_continue_or_delete(self):
        stranger = SimpleNamespace(id=uuid.uuid4(), role='user')
        for operation, status in ((lambda: image_threads.read_thread(stranger, str(self.root.id)), 404),
                                  (lambda: image_threads.followup(stranger, str(self.root.id), 'Blue'), 404),
                                  (lambda: image_threads.delete_thread(stranger, str(self.root.id)), 403)):
            with self.assertRaises(submission.Refused) as refusal:
                operation()
            self.assertEqual(refusal.exception.status, status)

    def test_only_admins_delete_threads_even_their_own(self):
        self.user.role = 'member'
        self.user.save(update_fields=['role'])
        with patch.object(provider, 'delete') as delete:
            with self.assertRaises(submission.Refused) as refusal:
                image_threads.delete_thread(self.user, str(self.root.id))
        self.assertEqual(refusal.exception.status, 403)
        delete.assert_not_called()
        self.assertTrue(Generation.objects.filter(pk=self.root.id).exists())

    def test_expiry_refuses_quote_submission_and_execution(self):
        self.root.interaction_expires_at = self.now - 1
        self.root.save(update_fields=['interaction_expires_at'])
        for quote in (True, False):
            with self.assertRaises(submission.Refused):
                image_threads.followup(self.user, str(self.root.id), 'Blue', quote=quote)
        item = SimpleNamespace(image_parent_id=self.root.id, image_thread_id=self.root.id, user_id=self.user.id, project_id=None, submission_input={'threadParentId': str(self.root.id), 'threadId': str(self.root.id)})
        with self.assertRaises(ValueError):
            image_threads.parent_for_execution(item)

    def child(self, **fields):
        return Generation.objects.create(id=uuid.uuid4(), image_thread_id=self.root.id, image_parent_id=self.root.id,
            kind='image', prompt='Blue', model='Nano Banana 3', aspect_ratio='4:5', resolution='2K', user_id=self.user.id,
            submission_input=self.root.submission_input, created_at=self.now + 1, updated_at=self.now + 1,
            **{'status': 'succeeded', 'task_id': 'turn-two', 'interaction_expires_at': self.now + provider.TTL_MS + 1000, **fields})

    def test_child_can_continue_after_parent_is_deleted(self):
        child = self.child()
        self.root.delete()
        with patch('apps.generation.services.submission.submit_generation', return_value={'id': 'new'}):
            self.assertEqual(image_threads.followup(self.user, str(child.id), 'Green'), {'id': 'new'})

    def test_inflight_turn_refuses_second_submission_and_deletion(self):
        self.child(status='running')
        with self.assertRaises(submission.Refused):
            image_threads.followup(self.user, str(self.root.id), 'Green')
        with self.assertRaises(submission.Refused):
            image_threads.delete_thread(self.user, str(self.root.id))

    def test_deleting_thread_deletes_every_provider_copy_keeps_costs_and_audits_each_turn(self):
        from apps.common.models import ActivityLog
        child = self.child()
        with patch.object(provider, 'delete') as delete, patch.dict('os.environ', {'MOCK_GENERATION': '0'}):
            result = image_threads.delete_thread(self.user, str(child.id))
        self.assertEqual({call.args[0] for call in delete.call_args_list}, {'turn-one', 'turn-two'})
        self.assertEqual(set(result['deletedIds']), {str(self.root.id), str(child.id)})
        self.assertEqual(Generation.objects.count(), 0)
        self.assertEqual(DeletedGenerationCost.objects.count(), 2)
        events = ActivityLog.objects.filter(action='delete')
        self.assertEqual({event.detail['id'] for event in events}, {str(self.root.id), str(child.id)})
        self.assertEqual({(event.user_id, event.detail['ownerId'], event.detail['taskId']) for event in events},
                         {(self.user.id, str(self.user.id), 'turn-one'), (self.user.id, str(self.user.id), 'turn-two')})

    def test_failed_provider_delete_keeps_local_receipts_for_retry(self):
        with patch.object(provider, 'delete', side_effect=ProviderError('unavailable')), patch.dict('os.environ', {'MOCK_GENERATION': '0'}):
            with self.assertRaises(submission.Refused) as refused:
                image_threads.delete_thread(self.user, str(self.root.id))
        self.assertEqual(refused.exception.status, 502)
        self.assertTrue(Generation.objects.filter(pk=self.root.id).exists())
        self.assertEqual(DeletedGenerationCost.objects.count(), 0)

    def test_admin_history_delete_reports_provider_failure_and_keeps_row(self):
        from apps.common.models import ActivityLog
        from apps.generation.history_writes import history_mutation
        request = SimpleNamespace(method='DELETE', query_params=SimpleNamespace(getlist=lambda name: [str(self.root.id)]))
        with patch.object(provider, 'delete', side_effect=ProviderError('unavailable')) as delete, \
                patch.object(image_threads, 'lock_thread', wraps=image_threads.lock_thread) as lock, \
                patch.dict('os.environ', {'MOCK_GENERATION': '0'}):
            response = history_mutation(request, self.user)
        self.assertEqual(response.status_code, 502)
        delete.assert_called_once()
        lock.assert_called_once_with(self.root.image_thread_id)
        self.assertTrue(Generation.objects.filter(pk=self.root.id).exists())
        self.assertEqual((DeletedGenerationCost.objects.count(), ActivityLog.objects.filter(action='delete').count()), (0, 0))

    def test_admin_history_delete_refuses_any_turn_while_its_thread_has_active_work(self):
        from apps.generation.history_writes import history_mutation
        active = self.child(status='queued', task_id=None)
        request = SimpleNamespace(method='DELETE', query_params=SimpleNamespace(getlist=lambda name: [str(self.root.id)]))
        with patch.object(provider, 'delete') as delete:
            response = history_mutation(request, self.user)
        self.assertEqual((response.status_code, response.data['error']), (409, 'GENERATION_REQUIRES_RECONCILIATION'))
        delete.assert_not_called()
        self.assertTrue(Generation.objects.filter(pk=self.root.id).exists())
        Generation.objects.filter(pk=active.id).update(status='failed')
        with patch.dict('os.environ', {'MOCK_GENERATION': '1'}):
            self.assertEqual(history_mutation(request, self.user).status_code, 200)
        self.assertFalse(Generation.objects.filter(pk=self.root.id).exists())

    def test_expiry_cleanup_is_local_only_and_never_revisits_cleared_rows(self):
        child = self.child()
        with patch.object(provider, 'delete') as delete, patch.object(provider, 'request') as request, \
                patch.dict('os.environ', {'MOCK_GENERATION': '0'}):
            result = image_threads.cleanup_expired(now=self.root.interaction_expires_at)
            again = image_threads.cleanup_expired(now=self.root.interaction_expires_at)
        self.assertEqual((result, again), ({'ok': True, 'expired': 1}, {'ok': True, 'expired': 0}))
        delete.assert_not_called()
        request.assert_not_called()
        self.root.refresh_from_db(); child.refresh_from_db()
        self.assertIsNone(self.root.interaction_expires_at)
        self.assertEqual(self.root.task_id, 'turn-one')
        self.assertIsNotNone(child.interaction_expires_at)
        self.assertEqual(Generation.objects.count(), 2)

    def best_of_root(self):
        identifier = uuid.uuid4()
        return Generation.objects.create(id=identifier, image_thread_id=identifier, kind='image', status='succeeded',
            prompt='Portrait of @alice', model='Nano Banana 3', aspect_ratio='4:5', resolution='2K', user_id=self.user.id,
            cost_cents=12, url='/api/media/chosen.png', submission_input={'interactionSession': False, 'generationOptions': {}},
            created_at=self.now, updated_at=self.now)

    def test_face_judged_root_without_session_can_start_a_session(self):
        root = self.best_of_root()
        read = image_threads.read_thread(self.user, str(root.id))
        self.assertEqual((read['parentId'], read['canContinue'], read['expiresAt']), (str(root.id), True, None))
        with patch('apps.generation.services.submission.submit_generation', return_value={'id': 'new'}) as submit:
            image_threads.followup(self.user, str(root.id), 'Make it blue')
        self.assertEqual(submit.call_args.kwargs['thread_parent'].id, root.id)
        contract = paid_guard.execution_contract(SimpleNamespace(user_id=self.user.id, kind='image', model='Nano Banana 3',
            submission_input={'interactionSession': True, 'threadSeed': True, 'threadParentId': str(root.id), 'threadId': str(root.id)}))
        with patch.dict('os.environ', {'GCP_PROJECT_ID': 'mock-project'}):
            quote = paid_guard.quote_for(contract, {'approved_scope': paid_guard.UNLIMITED_SCOPE, 'unlimited_new_jobs': True})
        self.assertEqual(quote['provider_payload_allowed_values']['previous_interaction_id'], [None])

    def test_read_thread_continues_from_latest_successful_turn(self):
        child = self.child()
        self.child(status='failed', task_id=None, interaction_expires_at=None)
        read = image_threads.read_thread(self.user, str(self.root.id))
        self.assertEqual((read['parentId'], read['canContinue'], read['expiresAt']), (str(child.id), True, child.interaction_expires_at))
        Generation.objects.filter(pk=child.id).update(interaction_expires_at=None)
        self.assertFalse(image_threads.read_thread(self.user, str(self.root.id))['canContinue'])

    def test_paid_guard_session_quote_uses_only_interactions_create(self):
        contract = paid_guard.execution_contract(self.root)
        with patch.dict('os.environ', {'GCP_PROJECT_ID': 'mock-project'}):
            quote = paid_guard.quote_for(contract, {'approved_scope': paid_guard.UNLIMITED_SCOPE, 'unlimited_new_jobs': True})
        self.assertEqual(len(quote['allowed_paid_endpoints']), 1)
        self.assertTrue(quote['allowed_paid_endpoints'][0].endswith('/locations/global/interactions'))
        self.assertEqual(quote['provider_payload_allowed_values']['model'], ['gemini-nano-banana-3'])

    def cancel_with_provider(self, *responses):
        from .services import cancellation
        self.root.status = 'running'
        self.root.save(update_fields=['status'])
        transport = ScriptedTransport(*responses)
        with patch('apps.generation.providers.omni.authentication', return_value=('https://aiplatform.googleapis.com/v1beta1/projects/fixture/locations/global/interactions', {})), \
                patch('apps.generation.providers.nb3_interactions.HttpTransport', return_value=transport):
            current, message = cancellation.cancel_generation(self.root.id, self.user, env={})
        return current, message, [call[0][:2] for call in transport.calls]

    def test_cancel_sends_only_the_cancel_and_leaves_confirmation_to_the_worker(self):
        current, message, calls = self.cancel_with_provider(HttpResult(200, b'{}'))
        self.assertEqual(calls, [('POST', 'https://aiplatform.googleapis.com/v1beta1/projects/fixture/locations/global/interactions/turn-one/cancel')])
        self.assertEqual((current.status, current.cancellation_state, current.cost_cents), ('running', 'requested', 6))
        self.assertIsNotNone(current.next_poll_at)
        self.assertEqual(message, 'Cancellation requested. Waiting for the provider to confirm the outcome.')

    def test_refused_cancel_of_a_finished_session_is_left_for_worker_to_save(self):
        current, _, calls = self.cancel_with_provider(HttpResult(400, b'{}'))
        self.assertEqual([method for method, _ in calls], ['POST'])
        self.assertEqual((current.status, current.cancellation_state), ('running', 'refused'))

    def test_followup_chains_only_while_the_measured_history_with_every_echoed_input_fits(self):
        turn = provider.output_bytes('4K', {})
        session = {'interactionSession': True}
        root = SimpleNamespace(submission_input=session, provider_usage={'interactionBytes': 126_000_000 + turn})
        self.assertEqual(provider.followup_session(root, '4K', {}), {'interactionSession': True})
        child = SimpleNamespace(submission_input=session, provider_usage={'interactionBytes': 126_000_000 + 2 * turn})
        self.assertEqual(provider.followup_session(child, '4K', {}), {'interactionSession': True, 'threadSeed': True})
        unmeasured = SimpleNamespace(submission_input=session, provider_usage=None)
        self.assertEqual(provider.followup_session(unmeasured, '4K', {}), {'interactionSession': True, 'threadSeed': True})
        chain_too_large = SimpleNamespace(submission_input=session, provider_usage={'interactionBytes': 3_000_000, 'interactionOversize': 'chain'})
        self.assertEqual(provider.followup_session(chain_too_large, '4K', {}), {'interactionSession': True, 'threadSeed': True})
        seed_too_large = SimpleNamespace(submission_input=session, provider_usage={'interactionBytes': 3_000_000, 'interactionOversize': 'seed'})
        self.assertEqual(provider.followup_session(seed_too_large, '4K', {}), {'interactionSession': False, 'threadSeed': True})


class ImageThreadMigrationTests(TransactionTestCase):
    def test_upgrade_from_previous_schema_preserves_existing_generations(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        previous = [node for node in latest if node[0] != 'generation'] + [('generation', '0016_generation_price_credit')]
        identifier = uuid.uuid4()
        try:
            executor.migrate(previous)
            old = executor.loader.project_state(previous).apps.get_model('generation', 'Generation')
            old.objects.create(id=identifier, kind='image', status='succeeded', model='Nano Banana 3', prompt='Original',
                aspect_ratio='4:5', cost_cents=6, url='/api/media/original.png', created_at=1, updated_at=1)
            MigrationExecutor(connection).migrate(latest)
            row = Generation.objects.get(pk=identifier)
            self.assertEqual((row.prompt, row.url, row.cost_cents), ('Original', '/api/media/original.png', 6))
            self.assertIsNone(row.image_thread_id)
            self.assertIsNone(row.interaction_expires_at)
            with connection.cursor() as cursor:
                cursor.execute("SELECT indisvalid FROM pg_index JOIN pg_class ON indexrelid=pg_class.oid WHERE relname='generations_image_thread_idx'")
                self.assertEqual(cursor.fetchone(), (True,))
        finally:
            MigrationExecutor(connection).migrate(latest)


class ImageThreadHTTPTests(TransactionTestCase):
    from apps.admin_dashboard.tests import SettingsTests
    setUp = SettingsTests.setUp
    cookie = SettingsTests.cookie

    def test_followup_quotes_and_admits_once_and_preserves_native_thread(self):
        from apps.admin_dashboard.tests import UID
        self.cookie()
        first = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'prompt': 'A teapot',
            'aspectRatio': '4:5', 'resolution': '2K', 'imageGenerationOptions': {'thinkingLevel': 'HIGH'}}, content_type='application/json')
        self.assertEqual(first.status_code, 200, first.content)
        root = Generation.objects.get(pk=first.json()['id'])
        self.assertEqual(root.image_thread_id, root.id)
        self.assertEqual(root.user_id, uuid.UUID(UID))
        Generation.objects.filter(pk=root.id).update(status='succeeded', task_id='native-root', interaction_expires_at=now_ms() + provider.TTL_MS,
                                                     provider_usage={'interactionBytes': 3_000_000})
        body = {'parentId': str(root.id), 'prompt': 'Make it blue'}
        quote = self.client.post('/api/generate/image/follow-up/quote', body, content_type='application/json')
        self.assertEqual(quote.status_code, 200, quote.content)
        self.assertGreater(quote.json()['priceCents'], 0)
        self.assertEqual(Generation.objects.count(), 1)
        followup = self.client.post('/api/generate/image/follow-up', body, content_type='application/json', HTTP_IDEMPOTENCY_KEY='image-thread-idempotency')
        self.assertEqual(followup.status_code, 200, followup.content)
        row = Generation.objects.get(pk=followup.json()['id'])
        self.assertEqual((row.image_thread_id, row.image_parent_id), (root.id, root.id))
        self.assertEqual(row.cost_cents, quote.json()['costCents'])
        self.assertEqual(row.submission_input['generationOptions'], {'thinkingLevel': 'HIGH'})
        self.assertEqual(row.submission_input['threadParentId'], str(root.id))
        self.assertEqual((row.submission_input['interactionSession'], row.submission_input.get('threadSeed')), (True, None))
        again = self.client.post('/api/generate/image/follow-up', body, content_type='application/json', HTTP_IDEMPOTENCY_KEY='image-thread-idempotency')
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(again.json()['id'], str(row.id))
        self.assertEqual(Generation.objects.count(), 2)
        conflict = self.client.post('/api/generate/image/follow-up', body, content_type='application/json', HTTP_IDEMPOTENCY_KEY='another-thread-idempotency')
        self.assertEqual(conflict.status_code, 409, conflict.content)
        read = self.client.get('/api/generate/image/thread', {'id': str(root.id)})
        self.assertEqual(len(read.json()['items']), 2)

    def test_reference_or_asset_requests_keep_best_of_and_are_threads_without_sessions(self):
        self.cookie()
        cases = (({'prompt': 'Portrait of @alice'}, False),
                 ({'prompt': 'Portrait of @alice', 'imageGenerationOptions': {'thinkingLevel': 'HIGH'}}, True),
                 ({'prompt': 'A teapot'}, True))
        for extra, session in cases:
            with self.subTest(extra=extra):
                response = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'aspectRatio': '4:5',
                    'resolution': '2K', **extra}, content_type='application/json')
                self.assertEqual(response.status_code, 200, response.content)
                row = Generation.objects.get(pk=response.json()['id'])
                self.assertIs(row.submission_input['interactionSession'], session)
                self.assertEqual(row.image_thread_id, row.id)

    def test_followup_of_face_judged_root_is_a_new_session_in_the_same_thread(self):
        self.cookie()
        first = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'prompt': 'Portrait of @alice',
            'aspectRatio': '4:5', 'resolution': '2K'}, content_type='application/json')
        root = Generation.objects.get(pk=first.json()['id'])
        Generation.objects.filter(pk=root.id).update(status='succeeded', url='/api/media/chosen.png')
        followup = self.client.post('/api/generate/image/follow-up', {'parentId': str(root.id), 'prompt': 'Make it blue'},
                                    content_type='application/json', HTTP_IDEMPOTENCY_KEY='best-of-follow-up')
        self.assertEqual(followup.status_code, 200, followup.content)
        row = Generation.objects.get(pk=followup.json()['id'])
        self.assertEqual((row.image_thread_id, row.image_parent_id), (root.id, root.id))
        self.assertIs(row.submission_input['interactionSession'], True)
        self.assertIs(row.submission_input['threadSeed'], True)

    def test_8k_followup_of_an_8k_session_is_a_single_turn_seeded_with_the_parent_image(self):
        from apps.generation.providers import gemini
        self.cookie()
        first = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'prompt': 'A teapot',
            'aspectRatio': '4:5', 'resolution': '8K'}, content_type='application/json')
        self.assertEqual(first.status_code, 200, first.content)
        root = Generation.objects.get(pk=first.json()['id'])
        self.assertIs(root.submission_input['interactionSession'], True)
        Generation.objects.filter(pk=root.id).update(status='succeeded', task_id='native-8k', url='/api/media/8k.png',
                                                     interaction_expires_at=now_ms() + provider.TTL_MS)
        followup = self.client.post('/api/generate/image/follow-up', {'parentId': str(root.id), 'prompt': 'Make it blue'},
                                    content_type='application/json', HTTP_IDEMPOTENCY_KEY='8k-follow-up')
        self.assertEqual(followup.status_code, 200, followup.content)
        row = Generation.objects.get(pk=followup.json()['id'])
        self.assertEqual((row.resolution, row.image_thread_id, row.image_parent_id), ('8K', root.id, root.id))
        self.assertEqual((row.submission_input['interactionSession'], row.submission_input['threadSeed']), (False, True))
        with patch.dict('os.environ', {'GCP_PROJECT_ID': 'mock-project'}):
            quote = paid_guard.quote_for(paid_guard.execution_contract(row), {'approved_scope': paid_guard.UNLIMITED_SCOPE, 'unlimited_new_jobs': True})
            self.assertEqual(quote['allowed_paid_endpoints'], [gemini.endpoint('Nano Banana 3', streaming=True)])

    def test_thread_routes_accept_only_their_own_methods(self):
        self.cookie()
        self.assertEqual(self.client.post('/api/generate/image/thread', {}, content_type='application/json').status_code, 405)
        self.assertEqual(self.client.get('/api/generate/image/follow-up').status_code, 405)
        self.assertEqual(self.client.delete('/api/generate/image/follow-up').status_code, 405)
        self.assertEqual(self.client.get('/api/generate/image/follow-up/quote').status_code, 405)

    def test_oversized_chained_retrieval_fails_the_turn_instead_of_polling_forever(self):
        from .services import executor, image_execution
        self.cookie()
        first = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'prompt': 'A teapot',
            'aspectRatio': '4:5', 'resolution': '2K'}, content_type='application/json')
        identifier = first.json()['id']
        def start(item, *, on_task, **kwargs):
            on_task('native-deep', interaction_expires_at=now_ms() + provider.TTL_MS)
            raise image_execution.task_pending()
        executor.process_generation(identifier, owner='test-deep-start', heartbeat=False, env={}, image_execute=start)
        def oversized(item, **kwargs):
            failure = ProviderError('This image session grew too large to retrieve. Generate a new image to continue.',
                                    code='response_too_large', may_have_submitted=False)
            failure.terminal = True
            raise failure
        result = executor.process_generation(identifier, owner='test-deep-poll', heartbeat=False, env={}, image_execute=oversized)
        self.assertEqual(result['kind'], 'failed')
        row = Generation.objects.get(pk=identifier)
        self.assertEqual((row.status, row.error, row.task_id), ('failed', 'This image session grew too large to retrieve. Generate a new image to continue.', 'native-deep'))
        self.assertEqual(row.cost_cents, first.json()['costCents'])
        self.assertGreater(row.cost_cents, 0)

    def test_oversized_followup_failure_makes_the_next_followup_a_fresh_session_from_the_parent_image(self):
        from .services import executor, image_execution
        self.cookie()
        first = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'prompt': 'A teapot',
            'aspectRatio': '4:5', 'resolution': '2K'}, content_type='application/json')
        root = Generation.objects.get(pk=first.json()['id'])
        Generation.objects.filter(pk=root.id).update(status='succeeded', task_id='native-root', url='/api/media/root.png',
            interaction_expires_at=now_ms() + provider.TTL_MS, provider_usage={'interactionBytes': 3_000_000})
        body = {'parentId': str(root.id), 'prompt': 'Make it blue'}
        chained = self.client.post('/api/generate/image/follow-up', body, content_type='application/json', HTTP_IDEMPOTENCY_KEY='oversize-chained')
        self.assertEqual(chained.status_code, 200, chained.content)
        identifier = chained.json()['id']
        self.assertIsNone(Generation.objects.get(pk=identifier).submission_input.get('threadSeed'))
        def start(item, *, on_task, **kwargs):
            on_task('native-oversize', interaction_expires_at=now_ms() + provider.TTL_MS)
            raise image_execution.task_pending()
        executor.process_generation(identifier, owner='test-oversize-start', heartbeat=False, env={}, image_execute=start)
        def oversized(item, **kwargs):
            failure = ProviderError(provider.SESSION_TOO_LARGE, code='response_too_large', may_have_submitted=False)
            failure.terminal = True
            raise failure
        executor.process_generation(identifier, owner='test-oversize-poll', heartbeat=False, env={}, image_execute=oversized)
        failed = Generation.objects.get(pk=identifier)
        self.assertEqual((failed.status, failed.error), ('failed', 'This image session grew too large to continue. '
                         'Your next refinement will start a fresh session from this image.'))
        read = self.client.get('/api/generate/image/thread', {'id': str(root.id)}).json()
        self.assertEqual((read['parentId'], read['canContinue']), (str(root.id), True))
        again = self.client.post('/api/generate/image/follow-up', body, content_type='application/json', HTTP_IDEMPOTENCY_KEY='oversize-reseed')
        self.assertEqual(again.status_code, 200, again.content)
        row = Generation.objects.get(pk=again.json()['id'])
        self.assertEqual((row.image_parent_id, row.submission_input['interactionSession'], row.submission_input['threadSeed']),
                         (root.id, True, True))
        with patch.dict('os.environ', {'GCP_PROJECT_ID': 'mock-project'}):
            quote = paid_guard.quote_for(paid_guard.execution_contract(row), {'approved_scope': paid_guard.UNLIMITED_SCOPE, 'unlimited_new_jobs': True})
        self.assertEqual(quote['provider_payload_allowed_values']['previous_interaction_id'], [None])

    def test_worker_persists_session_receipt_and_resumes_without_a_second_create(self):
        from apps.admin_dashboard.tests import UID
        from .services import executor, image_execution
        self.cookie()
        first = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'prompt': 'A teapot',
            'aspectRatio': '4:5', 'resolution': '2K'}, content_type='application/json')
        identifier = first.json()['id']
        expiry = now_ms() + provider.TTL_MS
        submitted = []
        def start(item, *, on_task, **kwargs):
            submitted.append(str(item.id))
            on_task('native-background', interaction_expires_at=expiry)
            raise image_execution.task_pending()
        result = executor.process_generation(identifier, owner='test-native-start', heartbeat=False, env={}, image_execute=start)
        self.assertEqual(result['kind'], 'pending')
        row = Generation.objects.get(pk=identifier)
        self.assertEqual((row.task_id, row.interaction_expires_at), ('native-background', expiry))
        Generation.objects.filter(pk=identifier).update(poll_error_count=20)
        # Short native polls must not exhaust the legacy adapter's twelve ten-minute deferrals.
        result = executor.process_generation(identifier, owner='test-native-poll', heartbeat=False, env={},
            image_execute=lambda *args, **kwargs: (_ for _ in ()).throw(image_execution.task_pending()))
        self.assertEqual(result['kind'], 'pending')
        def finish(item, **kwargs):
            self.assertEqual(item.task_id, 'native-background')
            return {'status': 'succeeded', 'url': '/api/media/native-master.png'}
        result = executor.process_generation(identifier, owner='test-native-finish', heartbeat=False, env={}, image_execute=finish)
        self.assertEqual(result['kind'], 'succeeded')
        self.assertEqual(len(submitted), 1)

    def queued_followup(self, key):
        self.cookie()
        first = self.client.post('/api/generate/image', {'model': 'Nano Banana 3', 'prompt': 'A teapot',
            'aspectRatio': '4:5', 'resolution': '2K'}, content_type='application/json')
        root = Generation.objects.get(pk=first.json()['id'])
        Generation.objects.filter(pk=root.id).update(status='succeeded', task_id='native-root', url='/api/media/root.png',
            interaction_expires_at=now_ms() + provider.TTL_MS)
        followup = self.client.post('/api/generate/image/follow-up', {'parentId': str(root.id), 'prompt': 'Make it blue'},
                                    content_type='application/json', HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(followup.status_code, 200, followup.content)
        self.assertGreater(followup.json()['costCents'], 0)
        return root, followup.json()['id']

    def test_followup_whose_parent_expired_in_the_queue_fails_unbilled_without_a_request(self):
        from .services import executor
        root, identifier = self.queued_followup('expired-in-queue')
        Generation.objects.filter(pk=root.id).update(interaction_expires_at=now_ms() - 1)
        created = []
        def execute(item, **kwargs):
            image_threads.parent_for_execution(item)
            created.append(item.id)
        result = executor.process_generation(identifier, owner='test-expired-parent', heartbeat=False, env={}, image_execute=execute)
        self.assertEqual(result['kind'], 'failed')
        row = Generation.objects.get(pk=identifier)
        self.assertEqual((row.status, row.error, row.cost_cents, row.cost_basis, created),
                         ('failed', image_threads.SESSION_EXPIRED, 0, 'not_billed', []))

    def test_worker_settled_turns_clear_cancellation_and_cancelled_turns_stop_polling(self):
        from .services import executor, image_execution
        outcomes = {'succeeded': {'status': 'succeeded', 'url': '/api/media/native-master.png'},
                    'cancelled': {'status': 'cancelled', 'cancellation_state': 'confirmed', 'cost_basis': 'cancelled_billing_unconfirmed'}}
        for index, (status, outcome) in enumerate(outcomes.items()):
            root, identifier = self.queued_followup(f'settle-{status}')
            def start(item, *, on_task, **kwargs):
                on_task(f'native-{status}', interaction_expires_at=now_ms() + provider.TTL_MS)
                raise image_execution.task_pending()
            executor.process_generation(identifier, owner=f'test-start-{index}', heartbeat=False, env={}, image_execute=start)
            Generation.objects.filter(pk=identifier).update(cancellation_state='requested')
            result = executor.process_generation(identifier, owner=f'test-settle-{index}', heartbeat=False, env={},
                                                 image_execute=lambda item, outcome=outcome, **kwargs: dict(outcome))
            self.assertEqual(result['kind'], status)
            row = Generation.objects.get(pk=identifier)
            self.assertEqual(row.status, status)
            self.assertEqual(row.cancellation_state, None if status == 'succeeded' else 'confirmed')
            self.assertIsNotNone(row.completed_at)
            if status == 'cancelled':
                self.assertIsNone(row.next_poll_at)
            Generation.objects.filter(image_thread_id=root.id).delete()
