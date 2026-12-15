"""transcribe_audio and generate_depth over both protocol eras.

Neither tool spends: a transcription is booked at 0 cents as on the web, a depth map is free. Both still take the agent's
running-job cap, rate limits and idempotency through the shared services the web uses. No provider is ever called: the
tools only queue rows for the audio and depth workers.
"""
import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from apps.admin_dashboard.models import AppSetting, UserLimit
from apps.admin_dashboard.workspace import AI_BLOCKED_KEY
from apps.authentication.session import sign_session
from apps.generation.models import Generation
from apps.generation.services.audio_submission import AUDIO_READY
from apps.mcp import results
from apps.mcp.tools.uploads import USABLE
from apps.mcp.tools.models import CATALOGUE_SCHEMA
from apps.mcp_auth import controls, policy
from apps.media.models import UploadSession
from apps.workers import depth_submission
from .support import ERAS, SITE, McpCase
from .test_results import StorageMixin, mov_bytes


def wav_bytes():
    return b'RIFF' + (36).to_bytes(4, 'little') + b'WAVEfmt ' + (16).to_bytes(4, 'little') + bytes(16) + b'data' + bytes(4)


class MediaJobTests(StorageMixin, McpCase):
    def setUp(self):
        super().setUp()
        self.use_storage()
        self.raw = self.token()

    def upload(self, purpose, data, mime, filename, *, owner=None, state='ready'):
        identifier = uuid.uuid4()
        key = f'uploads/{purpose}/{identifier}.bin'
        self.store(key, data, mime)
        return UploadSession.objects.create(
            id=identifier, actor_id=(owner or self.user).id, key=key, purpose=purpose, content_type=mime, byte_size=len(data),
            filename=filename, state=state, finalized_at=timezone.now() if state == 'ready' else None,
            expires_at=timezone.now() + timedelta(hours=1))

    def run_tool(self, tool, arguments, mode='legacy', raw=None):
        return self.call(raw or self.raw, tool, {'wait': False, **arguments}, mode)

    def submitted(self, result):
        self.assert_structured(result, results.RESULT_SCHEMA)
        return Generation.objects.get(pk=result.structured_content['generation']['id'])

    def test_listing_annotations_and_scope(self):
        self.assertNotIn('transcribe_audio', self.tool_names(self.token(scopes=('veevee.read',))))
        self.assertNotIn('generate_depth', self.tool_names(self.token(scopes=('veevee.read',))))
        for era in ERAS:
            async def tools(client):
                return {tool.name: tool for tool in (await client.list_tools()).tools}
            found = self.with_client(self.raw, era, tools)
            for name in ('transcribe_audio', 'generate_depth'):
                hints = found[name].annotations
                self.assertEqual((hints.read_only_hint, hints.destructive_hint, hints.idempotent_hint), (False, False, True))
            self.assertEqual(found['generate_depth'].input_schema['properties']['encoder']['enum'], ['vits', 'vitb', 'vitl'])
            self.assertEqual(found['transcribe_audio'].input_schema['required'], ['audioId'])

    def test_catalogue_lists_available_upload_jobs_and_honours_admin_blocks(self):
        sound = self.upload('audio-reference', wav_bytes(), 'audio/wav', 'take.wav')
        clip = self.upload('video-reference', mov_bytes(), 'video/quicktime', 'clip.mov')
        for era in ERAS:
            result = self.call(self.raw, 'list_models', mode=era)
            self.assert_structured(result, CATALOGUE_SCHEMA)
            jobs = {item['id']: item for item in result.structured_content['mediaJobs']}
            self.assertEqual(jobs['audio-transcription']['output'], {'field': 'details.transcript'})
            depth = jobs['depth-anything-local']
            self.assertEqual(depth['inputs']['properties']['encoder']['enum'], list(depth_submission.ENCODERS))
            self.assertEqual(depth['output'], {'mimeTypes': ['video/mp4']})
        AppSetting.objects.create(key=AI_BLOCKED_KEY, value=json.dumps({'providers': ['gemini'], 'models': ['depth-anything-local']}),
                                  updated_at=1)
        self.assertEqual(self.call(self.raw, 'list_models').structured_content['mediaJobs'], [])
        self.assert_tool_error(self.run_tool('generate_depth', {'videoId': str(clip.id)}), 'MODEL_UNAVAILABLE')
        self.assert_tool_error(self.run_tool('transcribe_audio', {'audioId': str(sound.id)}), 'MODEL_UNAVAILABLE')
        self.assertFalse(Generation.objects.exists())

    def test_transcription_queues_a_free_agent_audio_row(self):
        sound = self.upload('audio-reference', wav_bytes(), 'audio/wav', 'take.wav')
        for era in ERAS:
            row = self.submitted(self.run_tool('transcribe_audio', {'audioId': str(sound.id), 'idempotencyKey': f'tr-{era}-key-1'}, era))
            self.assertEqual((row.kind, row.status, row.cost_cents, row.cost_basis), ('audio', 'queued', 0, 'estimated'))
            self.assertEqual((row.created_via, row.provider_status, str(row.user_id)), ('mcp', AUDIO_READY, str(self.user.id)))
            self.assertEqual((row.submission_input['operation'], row.submission_input['originalName']), ('audio-transcription', 'take.wav'))
            self.assertEqual(row.reference_audios, ['/api/media/' + sound.key])

    def test_transcription_replay_returns_the_first_row_and_stores_one_snapshot(self):
        sound = self.upload('audio-reference', wav_bytes(), 'audio/wav', 'take.wav')
        first = self.submitted(self.run_tool('transcribe_audio', {'audioId': str(sound.id), 'idempotencyKey': 'tr-replay-key'}))
        again = self.submitted(self.run_tool('transcribe_audio', {'audioId': str(sound.id), 'idempotencyKey': 'tr-replay-key'}))
        self.assertEqual(first.id, again.id)
        self.assertEqual(Generation.objects.filter(kind='audio').count(), 1)
        self.assert_tool_error(self.run_tool('transcribe_audio', {'audioId': str(sound.id), 'name': 'other', 'idempotencyKey': 'tr-replay-key'}),
                               'IDEMPOTENCY_CONFLICT')

    def test_transcript_result_and_booked_price_match_web(self):
        sound = self.upload('audio-reference', wav_bytes(), 'audio/wav', 'take.wav')
        transcript = '[00:00] Synthetic transcript'
        self.client.cookies['veevee_session'] = sign_session(self.user)
        with patch('apps.media.audio.wait_for_audio') as wait:
            wait.return_value = Generation(prompt=transcript, updated_at=1)
            web = self.client.post('/api/audio/transcribe', {'audioRef': '/api/media/' + sound.key, 'name': 'take.wav'},
                                   content_type='application/json', HTTP_ORIGIN=SITE)
        self.assertEqual(web.status_code, 200, web.content)
        row = self.submitted(self.run_tool('transcribe_audio', {'audioId': str(sound.id), 'name': 'take.wav'}))
        self.assertEqual(row.cost_cents, web.json()['costCents'])
        Generation.objects.filter(pk=row.id).update(status='succeeded', prompt=transcript)
        done = self.call(self.raw, 'get_generation', {'id': str(row.id)})
        self.assert_structured(done, results.RESULT_SCHEMA)
        self.assertEqual(done.structured_content['generation']['details']['transcript'], web.json()['transcript'])

    def test_transcription_input_checks(self):
        picture = self.upload('image-reference', b'x', 'image/png', 'a.png')
        unfinished = self.upload('audio-reference', wav_bytes(), 'audio/wav', 'later.wav', state='uploading')
        self.assert_tool_error(self.run_tool('transcribe_audio', {'audioId': str(uuid.uuid4())}), 'NOT_FOUND')
        self.assert_tool_error(self.run_tool('transcribe_audio', {'audioId': str(picture.id)}), 'INVALID_INPUT')
        self.assert_tool_error(self.run_tool('transcribe_audio', {'audioId': str(unfinished.id)}), 'INVALID_INPUT')
        self.assertFalse(Generation.objects.exists())

    def test_depth_queues_a_free_agent_job_and_replays(self):
        clip = self.upload('video-reference', mov_bytes(), 'video/quicktime', 'clip.mov')
        for era in ERAS:
            result = self.run_tool('generate_depth', {'videoId': str(clip.id), 'encoder': 'vits', 'trackCharacters': True,
                                                      'idempotencyKey': f'dp-{era}-key-1'}, era)
            row = self.submitted(result)
            self.assertTrue(result.structured_content['generation']['params']['trackCharacters'])
            self.assertEqual((row.kind, row.status, row.cost_cents, row.resolution, row.track_characters),
                             ('depth', 'queued', 0, 'vits', True))
            self.assertEqual((row.created_via, row.reference_videos, row.model), ('mcp', [clip.key], 'Depth Anything (Local)'))
            replay = self.submitted(self.run_tool('generate_depth', {'videoId': str(clip.id), 'encoder': 'vits', 'trackCharacters': True,
                                                                     'idempotencyKey': f'dp-{era}-key-1'}, era))
            self.assertEqual(row.id, replay.id)
        self.assertEqual(Generation.objects.filter(kind='depth').count(), len(ERAS))

    def test_queued_depth_jobs_leave_the_running_job_cap_free_and_keep_their_own_queue_limit(self):
        # Depth jobs cannot be cancelled and wait for the single GPU worker, so they must not hold agent slots.
        clip = self.upload('video-reference', mov_bytes(), 'video/quicktime', 'clip.mov')
        UserLimit.objects.create(user_id=self.user.id, key=policy.ACTIVE_JOBS_LIMIT, value='2', updated_at=1)
        for index in range(depth_submission.DEPTH_QUEUE_LIMIT):
            self.submitted(self.run_tool('generate_depth', {'videoId': str(clip.id), 'idempotencyKey': f'queue-key-{index}'}))
        self.assertEqual(controls.active_jobs(self.user.id), 0)
        self.assertEqual(self.call(self.raw, 'get_account').structured_content['activeJobs'], 0)
        self.assert_tool_error(self.run_tool('generate_depth', {'videoId': str(clip.id), 'idempotencyKey': 'queue-key-x'}), 'CONCURRENCY_LIMIT')
        self.assertEqual(Generation.objects.count(), depth_submission.DEPTH_QUEUE_LIMIT)
        sound = self.upload('audio-reference', wav_bytes(), 'audio/wav', 'take.wav')
        self.submitted(self.run_tool('transcribe_audio', {'audioId': str(sound.id), 'idempotencyKey': 'tx-key-1'}))
        self.assertEqual(controls.active_jobs(self.user.id), 1)

    def test_depth_input_checks(self):
        sound = self.upload('audio-reference', wav_bytes(), 'audio/wav', 'take.wav')
        self.assert_tool_error(self.run_tool('generate_depth', {'videoId': str(uuid.uuid4())}), 'NOT_FOUND')
        self.assert_tool_error(self.run_tool('generate_depth', {'videoId': str(sound.id)}), 'INVALID_INPUT')
        self.assertFalse(Generation.objects.exists())

    def test_upload_reference_lists_the_new_tools(self):
        self.assertIn('transcribe_audio.audioId', USABLE['audio'])
        self.assertIn('generate_depth.videoId', USABLE['video'])
