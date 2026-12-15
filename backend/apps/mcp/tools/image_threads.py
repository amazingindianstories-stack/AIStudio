"""Read and continue Nano Banana 3 image threads through the web's shared service."""
from apps.generation.services import image_threads, submission
from .. import paid, results
from ..registry import USER_DATA, ToolResult, obj, register
from ..runtime import db
from ..shapes import iso
from .generate import PAID_RESULT, PREPARE, summary

TURN = results.obj({
    'id': results.UUID, 'parentId': results.nullable(results.UUID),
    'status': {'enum': list(results.STATUSES)}, 'prompt': results.STRING,
    'costCents': results.INTEGER, 'canCancel': results.BOOLEAN,
})
THREAD = results.obj({
    'items': {'type': 'array', 'items': TURN}, 'parentId': results.nullable(results.UUID),
    'canContinue': results.BOOLEAN, 'expiresAt': results.nullable(results.STRING),
})


def read_thread(user, identifier):
    try:
        thread = image_threads.read_thread(user, identifier)
    except submission.Refused as refused:
        raise paid.from_refused(refused) from None
    items = thread['items']
    parent = next((turn for turn in items if turn['id'] == thread['parentId']), {})
    active = any(turn['status'] in ('queued', 'running') for turn in items)
    return {
        'items': [{'id': turn['id'], 'parentId': turn.get('imageParentId'), 'status': turn['status'],
                   'prompt': turn['prompt'], 'costCents': turn['priceCents'], 'canCancel': turn['canCancel']}
                  for turn in items],
        'parentId': thread['parentId'],
        'canContinue': thread['canContinue'] and parent.get('userId') == str(user.id) and not active,
        'expiresAt': iso(thread['expiresAt']),
    }


@register(
    name='get_image_thread', title='Get a Nano Banana 3 image thread', scope='veevee.read', read_only=True,
    description=('List the chronological turns in an image refinement thread. Pass any turn generation id. '
                 'Use parentId with refine_image when canContinue is true. Use get_generation with a turn id '
                 'for its result and downloads. ' + USER_DATA),
    input_schema=obj({'id': {**results.UUID, 'description': 'A generation id in the thread.'}}, ('id',)),
    output_schema=THREAD)
async def get_image_thread(call):
    thread = await db(read_thread, call.principal.user, call.arguments['id'])
    return ToolResult(thread, f"Found {len(thread['items'])} turns.")


def submit_followup(user, body, **options):
    return image_threads.followup(user, body['parentId'], body['prompt'], **options)


def prepare_followup(principal, arguments):
    user = principal.user
    parent = image_threads.get_turn(user, arguments['parentId'])
    body = {'parentId': str(parent.id), 'prompt': arguments['prompt'].strip()}
    price = image_threads.price_followup(user, parent, body['prompt'])
    description = summary('image', {'name': parent.model}, {'resolution': parent.resolution,
                                                           'aspectRatio': parent.aspect_ratio})
    return paid.Priced(body, body, price['priceCents'], f'Refine {description}', submit_followup)


PREPARE['refine_image'] = prepare_followup


@register(
    name='refine_image', title='Refine a Nano Banana 3 image', scope='veevee.generate', read_only=False,
    idempotent=True, open_world=True,
    description=('Continue a finished Nano Banana 3 image turn that you own. Pass the generation id as parentId '
                 'and describe the change in prompt. Each turn is a new paid image job, with the parent’s output '
                 'settings and location. Only one turn may run at a time. If the conversation grows too large, the '
                 'web’s fallback starts from the parent image with fresh context. The result reports this as '
                 'imageThread.contextReset. Use get_image_thread to find the current parent and session expiry.'
                 + PAID_RESULT + USER_DATA),
    input_schema=obj({
        'parentId': {**results.UUID, 'description': 'The finished parent turn generation id from get_image_thread.'},
        'prompt': {**results.STRING, 'minLength': 1, 'description': 'Describe what to change in the image.'},
        **paid.PAID_CONTROLS,
    }, ('parentId', 'prompt')),
    output_schema=results.RESULT_SCHEMA)
async def refine_image(call):
    priced = await db(paid.price_of, prepare_followup, call.principal, call.arguments)
    return await paid.run(call, 'refine_image', priced)
