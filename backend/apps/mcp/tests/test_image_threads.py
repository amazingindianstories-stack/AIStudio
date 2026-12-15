"""Nano Banana 3 refinement through the authenticated MCP protocol."""
from apps.authentication.session import sign_session
from apps.common.leases import now_ms
from apps.generation.models import Generation
from apps.generation.providers import nb3_interactions
from apps.mcp import results
from apps.mcp.registry import REGISTRY
from apps.projects.models import Project
from .support import ERAS, SITE, McpCase
from .test_results import StorageMixin, png_bytes


class ImageThreadTests(StorageMixin, McpCase):
    def setUp(self):
        super().setUp()
        self.use_storage()
        self.raw = self.token(auto_approve=0)
        self.client.cookies['veevee_session'] = sign_session(self.user)

    def root(self, resolution='2K'):
        response = self.call(self.raw, 'generate_image', {'model': 'nano-banana-3', 'prompt': 'A teapot',
                             'resolution': resolution, 'aspectRatio': '4:5', 'imageGenerationOptions': {'thinkingLevel': 'HIGH'},
                             'wait': False})
        self.assert_structured(response, results.RESULT_SCHEMA)
        approved = self.call(self.raw, 'generate_image', response.structured_content['next']['arguments'])
        self.assert_structured(approved, results.RESULT_SCHEMA)
        generation = approved.structured_content['generation']
        self.assertEqual(generation['imageThread']['id'], generation['id'])
        row = Generation.objects.get(pk=generation['id'])
        row.status = 'succeeded'
        row.url = self.store(f'generations/{row.id}.png', png_bytes(), 'image/png')
        row.task_id = 'private-interaction-id'
        row.interaction_expires_at = now_ms() + nb3_interactions.TTL_MS
        row.provider_usage = {'interactionBytes': 3_000_000}
        row.save()
        return row

    def estimate(self, arguments, era):
        estimate = self.call(self.raw, 'estimate_cost', {'tool': 'refine_image', 'arguments': arguments}, era)
        self.assert_structured(estimate, REGISTRY['estimate_cost'].output_schema)
        return estimate.structured_content

    def test_catalogue_advertises_refinement_tools(self):
        token = self.token()
        result = self.call(token, 'list_models')
        self.assertFalse(result.is_error, result.content)
        banana = next(model for model in result.structured_content['models'] if model['id'] == 'nano-banana-3')
        self.assertEqual(banana['inputs']['imageThread']['followUpTool'], 'refine_image')
        self.assertEqual(banana['inputs']['imageThread']['readTool'], 'get_image_thread')
        self.assertIn('refine_image', self.tool_names(token))
        self.assertIn('get_image_thread', self.tool_names(token))

    def test_refinement_matches_web_quote_and_replays_while_turn_is_queued(self):
        for era in ERAS:
            with self.subTest(era=era):
                root = self.root()
                arguments = {'parentId': str(root.id), 'prompt': 'Make it blue', 'wait': False}
                quote = self.estimate(arguments, era)
                web = self.client.post('/api/generate/image/follow-up/quote', arguments, content_type='application/json', HTTP_ORIGIN=SITE)
                self.assertEqual(web.status_code, 200, web.content)
                self.assertEqual(quote['costCents'], web.json()['priceCents'])
                attempt = {**arguments, 'quoteToken': quote['token'], 'confirmedByUser': True}
                approved = self.call(self.raw, 'refine_image', attempt, era)
                self.assert_structured(approved, results.RESULT_SCHEMA)
                generation = approved.structured_content['generation']
                row = Generation.objects.get(pk=generation['id'])
                self.assertEqual((row.created_via, row.image_thread_id, row.image_parent_id), ('mcp', root.id, root.id))
                self.assertEqual(row.price_cents, quote['costCents'])
                self.assertTrue(row.submission_input['interactionSession'])
                self.assertEqual(row.submission_input['generationOptions'], {'thinkingLevel': 'HIGH', 'background': 'auto'})
                self.assertEqual(generation['imageThread'], {
                    'id': str(root.id), 'parentId': str(root.id), 'expiresAt': None, 'contextReset': False})
                self.assertTrue(generation['canCancel'])
                replay = self.call(self.raw, 'refine_image', attempt, era)
                self.assertEqual(replay.structured_content['generation']['id'], str(row.id))
                thread = self.call(self.raw, 'get_image_thread', {'id': str(row.id)}, era)
                self.assert_structured(thread, REGISTRY['get_image_thread'].output_schema)
                self.assertEqual([turn['id'] for turn in thread.structured_content['items']], [str(root.id), str(row.id)])
                self.assertEqual(thread.structured_content['parentId'], str(root.id))
                self.assertFalse(thread.structured_content['canContinue'])
                self.assertNotIn(root.task_id, str(thread.structured_content))
                fresh_quote = self.estimate(arguments, era)
                conflict = self.call(self.raw, 'refine_image', {**attempt, 'quoteToken': fresh_quote['token']}, era)
                self.assertIn('current turn', self.assert_tool_error(conflict, 'INVALID_INPUT')['message'])
                self.assertEqual(Generation.objects.filter(image_parent_id=root.id).count(), 1)
                row.status = 'cancelled'
                row.save(update_fields=['status'])
                thread = self.call(self.raw, 'get_image_thread', {'id': str(row.id)}, era)
                self.assertTrue(thread.structured_content['canContinue'])

    def test_oversized_context_uses_same_fallback_as_web_and_reports_reset(self):
        for resolution, use_session in (('2K', True), ('8K', False)):
            with self.subTest(resolution=resolution):
                root = self.root(resolution)
                root.provider_usage = {'interactionBytes': nb3_interactions.CHAIN_BUDGET}
                root.save(update_fields=['provider_usage'])
                args = {'parentId': str(root.id), 'prompt': 'Make it blue', 'wait': False}
                quote = self.estimate(args, 'legacy')
                reply = self.call(self.raw, 'refine_image', {**args, 'quoteToken': quote['token'], 'confirmedByUser': True})
                self.assert_structured(reply, results.RESULT_SCHEMA)
                item = reply.structured_content['generation']
                row = Generation.objects.get(pk=item['id'])
                self.assertTrue(item['imageThread']['contextReset'])
                self.assertTrue(row.submission_input['threadSeed'])
                self.assertEqual(row.submission_input['interactionSession'], use_session)
                self.assertEqual(row.image_parent_id, root.id)

    def test_owner_visibility_expiry_and_budget_checks(self):
        root = self.root()
        args = {'parentId': str(root.id), 'prompt': 'Refine', 'wait': False}
        other = self.token(self.make_user('other@example.invalid', 'Other', 'user'))
        self.assert_tool_error(self.call(other, 'get_image_thread', {'id': str(root.id)}), 'NOT_FOUND')
        self.assert_tool_error(self.call(other, 'refine_image', args), 'NOT_FOUND')
        self.assert_tool_error(self.call(self.token(self.admin), 'refine_image', args), 'INVALID_INPUT')
        poor = self.token(cap=1, auto_approve=0)
        quote = self.call(poor, 'refine_image', args)
        self.assert_structured(quote, results.RESULT_SCHEMA)
        self.assert_tool_error(self.call(poor, 'refine_image', quote.structured_content['next']['arguments']), 'BUDGET_EXCEEDED')
        hidden = Project.objects.create(name='Private', access='admin', created_at=1, updated_at=1)
        Generation.objects.filter(pk=root.id).update(project=hidden)
        self.assert_tool_error(self.call(self.raw, 'get_image_thread', {'id': str(root.id)}), 'NOT_FOUND')
        Generation.objects.filter(pk=root.id).update(project=None, interaction_expires_at=now_ms() - 1)
        expired = self.call(self.raw, 'refine_image', args)
        self.assertIn('expired', self.assert_tool_error(expired, 'INVALID_INPUT')['message'])
        self.assertEqual(Generation.objects.count(), 1)
