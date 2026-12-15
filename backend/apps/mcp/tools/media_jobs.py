"""Audio transcription and depth maps: transcribe_audio and generate_depth.

Both take the caller's own finished upload (``upload_reference``) and go through the shared services the web uses
(``audio_submission.submit_transcription`` and ``workers.depth_submission.submit_depth``), with the agent's origin and
``controls.admit_paid_submission`` in the row's transaction. That makes the running-job cap, the rate limits and the
idempotency receipts apply exactly as for a paid job, although neither books spend (a queued depth map does not count
as a running job, since it cannot be cancelled; its own queue limit bounds it):

- a transcription books cost 0 (``estimated``), the same as the web does today; no pricing is invented here;
- a depth map is free and runs on the local GPU worker (one user may hold ``DEPTH_QUEUE_LIMIT`` queued or running).

They reuse ``paid.run`` (hold, result, receipts) with a cost of 0, which always auto-approves, so they take no quote.
"""
from apps.generation.services import audio_submission, submission
from apps.generation.services.submission import Refused
from apps.media.audio_inputs import InvalidAudioType
from apps.media.models import UploadSession
from apps.media.storage import MediaTooLargeError
from apps.workers import depth_submission
from .. import errors, paid, results
from ..registry import USER_DATA, obj, register
from ..runtime import db
from .generate import LOCATION, UUID, location, uploaded

WAIT = {key: paid.PAID_CONTROLS[key] for key in ('wait', 'maxWaitSeconds', 'idempotencyKey')}
NO_SPEND = (' Starts at once and books no spend, but counts against the call rate limits (get_account shows them). '
            'Each call without an idempotencyKey starts a new job.')


def owned_upload(user, identifier, name):
    row = UploadSession.objects.filter(pk=identifier, actor_id=user.id).first()
    if row is None:
        raise errors.ToolError(errors.NOT_FOUND, f'{name}: no upload {identifier} of yours exists. Use upload_reference first.')
    return row


def transcription_submit(user, body, *, idempotency_key=None, origin=None, admit=None):
    try:
        row = audio_submission.submit_transcription(user, ref=body['ref'], name=body['name'], project_id=body.get('projectId'),
                                                    idempotency_key=idempotency_key, origin=origin, admit=admit)
    except MediaTooLargeError:
        raise Refused(400, {'error': 'Audio files must be 15 MB or smaller.'}) from None
    except InvalidAudioType:
        raise Refused(400, {'error': 'Use a common audio file such as MP3, WAV, M4A, OGG, AAC, FLAC or WebM.'}) from None
    return {'id': str(row.id)}


def prepare_transcription(principal, arguments):
    user = principal.user
    row = owned_upload(user, arguments['audioId'], 'transcribe_audio')
    ref = uploaded(row, 'audio', 'transcribe_audio')
    values = location({'projectId': arguments.get('projectId')})
    submission.refuse_hidden_project(user, values)
    name = (arguments.get('name') or row.filename or 'audio')[:200]
    return paid.Priced({'audioId': str(row.id), 'name': name, **values}, {'ref': ref, 'name': name, **values}, 0,
                       'Transcribe audio (Gemini)', transcription_submit)


def depth_submit(user, body, *, idempotency_key=None, origin=None, admit=None):
    try:
        item = depth_submission.submit_depth(user, key=body['key'], encoder=body['encoder'], name=body['name'],
                                             track_characters=body['trackCharacters'], project_id=body.get('projectId'),
                                             folder_id=body.get('folderId'), idempotency_key=idempotency_key, origin=origin,
                                             admit=admit)
    except Refused as refused:
        if refused.code == 'DEPTH_QUEUE_FULL':
            raise errors.ToolError(errors.CONCURRENCY_LIMIT, f'{refused} You can have {depth_submission.DEPTH_QUEUE_LIMIT} '
                                                              'depth jobs queued or running at once.') from None
        raise
    return {'id': item['id']}


def prepare_depth(principal, arguments):
    user = principal.user
    row = owned_upload(user, arguments['videoId'], 'generate_depth')
    uploaded(row, 'video', 'generate_depth')
    values = location(arguments)
    submission.refuse_hidden_project(user, values)
    encoder = arguments.get('encoder') or 'vitb'
    name = (arguments.get('name') or row.filename or '')[:200]
    tracking = arguments.get('trackCharacters') is True
    canonical = {'videoId': str(row.id), 'encoder': encoder, 'trackCharacters': tracking, 'name': name, **values}
    body = {'key': row.key, 'encoder': encoder, 'name': name, 'trackCharacters': tracking, **values}
    return paid.Priced(canonical, body, 0, f'Depth map ({encoder})', depth_submit)


def transcribe_schema():
    return obj({
        'audioId': {**UUID, 'description': 'Your own audio upload id from upload_reference (MP3, WAV, M4A, OGG, AAC, FLAC or WebM, up to 15 MB).'},
        'name': {'type': 'string', 'maxLength': 200, 'description': 'A label stored with the transcription; defaults to the upload filename.'},
        'projectId': LOCATION['projectId'], **WAIT}, ('audioId',))


def depth_schema():
    return obj({
        'videoId': {**UUID, 'description': 'Your own video upload id from upload_reference (MP4, MOV or WebM). Library generations are not accepted.'},
        'encoder': {'enum': list(depth_submission.ENCODERS), 'default': 'vitb',
                    'description': 'Depth Anything encoder: vits is fastest, vitl is the most detailed.'},
        'trackCharacters': {'type': 'boolean', 'default': False, 'description': 'Also track characters across the clip.'},
        'name': {'type': 'string', 'maxLength': 200, 'description': 'A label for the depth map; defaults to the upload filename.'},
        **LOCATION, **{**WAIT, 'wait': {**WAIT['wait'], 'default': False,
                                        'description': 'Wait for the result (up to maxWaitSeconds). Depth maps run on a shared GPU '
                                                       'worker and usually take longer than that, so the default is not to wait.'}}},
        ('videoId',))


PREPARE = {'transcribe_audio': prepare_transcription, 'generate_depth': prepare_depth}


@register(
    name='transcribe_audio', title='Transcribe audio', scope='veevee.generate', read_only=False, idempotent=True, open_world=True,
    description=('Transcribe one of your audio uploads into a timestamped transcript (speech, music and sound effects) with Gemini, '
                 'as the web Transcribe action does. Upload the file with upload_reference (audio) first. By default waits up to '
                 '45 s; the finished result carries details.transcript and the audio row appears in your library. '
                 'It counts as a running job until it finishes. '
                 'A transcription is booked at 0 cents, as on the web.' + NO_SPEND + ' ' + USER_DATA),
    input_schema=transcribe_schema, output_schema=results.RESULT_SCHEMA)
async def transcribe_audio(call):
    priced = await db(paid.price_of, PREPARE['transcribe_audio'], call.principal, call.arguments)
    return await paid.run(call, 'transcribe_audio', priced)


@register(
    name='generate_depth', title='Generate a depth map video', scope='veevee.generate', read_only=False, idempotent=True,
    open_world=False,
    description=('Make a depth map video from one of your video uploads with Depth Anything on Veevee\'s local GPU worker. Upload the '
                 'video with upload_reference (video) first. Free of charge. Jobs run one at a time in order, so by default the call '
                 'returns the id at once; keep waiting with get_generation. Depth jobs cannot be cancelled and do not count as running '
                 f'jobs; you can have {depth_submission.DEPTH_QUEUE_LIMIT} queued or running at once.' + NO_SPEND + ' ' + USER_DATA),
    input_schema=depth_schema, output_schema=results.RESULT_SCHEMA)
async def generate_depth(call):
    if 'wait' not in call.arguments:
        call.arguments['wait'] = False
    priced = await db(paid.price_of, PREPARE['generate_depth'], call.principal, call.arguments)
    return await paid.run(call, 'generate_depth', priced)
