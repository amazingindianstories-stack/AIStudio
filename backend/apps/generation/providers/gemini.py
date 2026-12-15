"""Gemini image payload and request; only Nano Banana 3 retries an unbilled busy answer in place, briefly."""
import json
import os
import random
import re
import time
from apps.generation.model_registry import model_definition, capability
from apps.generation import provider_errors
from apps.generation.services.deadline import Cancellation, QUEUE_EXECUTION_DEADLINE_MS
from apps.integrations import google_genai
from apps.integrations.transport import HttpTransport, ProviderError

# Callers without a registry model (the hidden Higgsfield video auto-frame) keep Nano Banana Pro.
DEFAULT_MODEL = 'Nano Banana Pro'
MAX_IMAGES = 14
# Vertex AI refuses these sampling fields for Nano Banana 2.1 ("Setting any of these parameters returns an API error",
# docs.cloud.google.com/vertex-ai/generative-ai/docs/models/gemini/nano-banana-2-1, read 2026-11-26) and Nano Banana 3
# ("Setting ... seed ... returns an HTTP 400 INVALID_ARGUMENT error", docs.cloud.google.com/gemini/platform/models/gemini/
# nano-banana-3, read 2026-12-11), so the seed the job records is not sent there.
VERTEX_NO_SEED = frozenset({'gemini-nano-banana-2.1', 'gemini-nano-banana-3'})
# The image comes back base64-inlined in the JSON, so a 4K photo passed the 32 MB transport default (production job
# d97b30c3, 2026-12-05: response_too_large). Google lists 4K output at about 16 MP (ai.google.dev/gemini-api/docs/nanobanana,
# read 2026-12-05); at 3584x4800 (17.2 MP) even an incompressible RGBA PNG is 69 MB, 92 MB as base64. The image is not
# alone, though: a live Vertex 2.1 4K 3:4 response (2026-12-05) was 48.6 MB, of which 31.2 MB was the base64 answer image,
# 14.9 MB its thoughtSignature and 2.5 MB a thought image (see final_image). 128 MB is 2.6 times that photo.
MAX_RESPONSE_BYTES = 128 * 1024 * 1024
# Hard mask editing takes a BASE_IMAGE and MASK of at most about 2048x2048 pixels at any aspect ratio. Vertex refused
# every larger pair with HTTP 400 INVALID_ARGUMENT "Mask image (3136x1344) exceeds the maximum 2K size for masked
# editing ... up to ~4.19 megapixels total, e.g., 2048x2048 at 1:1 or 2720x1530 at 16:9" (production, 2026-12-14/15:
# 4K and 8K Nano Banana 3 outputs used as the base).
MASK_EDIT_MAX_PIXELS = 2048 * 2048


def definition(display=None):
    """The registry entry for a Gemini image model; unknown names keep Nano Banana Pro."""
    found = model_definition(display) or model_definition(DEFAULT_MODEL)
    if found.get('provider') != 'gemini' or not found.get('providerModelId'):
        raise ValueError(f"{found['name']} has no configured Gemini image model.")
    return found


def endpoint(display=None, env=None, *, streaming=False):
    return google_genai.model_url(definition(display)['providerModelId'],
                                  method='streamGenerateContent' if streaming else 'generateContent', env=env)


def build_parts(assembled, display=None, *, mask_edit=None, task=None, layers=None):
    from apps.generation.prompting.shot_spec import build_cast_policy
    groups = assembled['groups']
    count = sum(len(group['images']) for group in groups)
    if task == 'UPSCALE':
        # Direct UPSCALE forbids any text prompt (HTTP 400 INVALID_ARGUMENT).
        if count < 1 or count > MAX_IMAGES:
            raise ValueError(f'{display or DEFAULT_MODEL} UPSCALE requires 1 to {MAX_IMAGES} input images (got {count}).')
        return [{'inlineData': {'mimeType': image['mimeType'], 'data': image['data']}}
                for group in groups for image in group['images']]
    if mask_edit:
        if count + 2 > MAX_IMAGES:
            raise ValueError(f'Too many reference images: {count + 2}. {display or DEFAULT_MODEL} accepts at most {MAX_IMAGES} images per prompt.')
        base, mask = mask_edit['baseImage'], mask_edit['mask']
        parts = [
            {'inlineData': {'mimeType': base['mimeType'], 'data': base['data']}, 'imageMetadata': {'referenceType': 'BASE_IMAGE'}},
            {'inlineData': {'mimeType': mask['mimeType'], 'data': mask['data']}, 'imageMetadata': {'referenceType': 'MASK'}},
        ]
        for group in groups:
            parts.append({'text': group['header']})
            parts.extend({'inlineData': {'mimeType': image['mimeType'], 'data': image['data']}} for image in group['images'])
        parts.append({'text': assembled['instruction']})
        return parts
    if count > MAX_IMAGES:
        raise ValueError(f'Too many reference images: {count}. {display or DEFAULT_MODEL} accepts at most {MAX_IMAGES} images per prompt — remove {count - MAX_IMAGES}.')
    budget, parts, identity = MAX_IMAGES - count, [], False
    for group in groups:
        parts.append({'text': group['header']})
        parts.extend({'inlineData': {'mimeType': image['mimeType'], 'data': image['data']}} for image in group['images'])
        identity = identity or bool(group.get('identity'))
        for tile in group.get('tiles') or []:
            if budget <= 0:
                break
            parts.append({'inlineData': {'mimeType': tile['mimeType'], 'data': tile['data']}})
            budget -= 1
    instruction = assembled['instruction']
    shot = assembled.get('shotInstruction')
    parts.append({'text': shot if shot is not None else 'SCENE: ' + instruction if groups else instruction})
    if layers:
        requested = layers.get('maxImages') or 4
        parts.append({'text': (f'Decompose this composition into {requested} separate full-canvas transparent RGBA PNG '
                               'layers (Layer 0: clean inpainted background; subsequent layers: isolated foreground '
                               'objects, graphics, and text). Return each layer as a separate image.')})
    cast = build_cast_policy(instruction, identity)
    if cast:
        parts.append({'text': cast})
    if identity:
        parts.append({'text': 'FINAL CHECK: every person referenced above must be a 1:1 photographic match to their reference images (bone structure, eyes, nose, lips, jawline, skin tone, apparent age). If not, correct it.'})
    return parts


def retry_delay_ms(text):
    try:
        details = json.loads(text).get('error', {}).get('details')
        if not isinstance(details, list):
            return None
        for detail in details:
            if isinstance(detail.get('@type'), str) and detail['@type'].endswith('RetryInfo'):
                match = re.fullmatch(r'([0-9.]+)s', str(detail.get('retryDelay', '')))
                if match:
                    return min(max(float(match[1]) * 1000, 1000), 60000)
    except (ValueError, AttributeError):
        pass
    return None


def fit_mask_edit(base, mask):
    """The BASE_IMAGE and MASK to send, as ``{'mimeType', 'data'}`` pairs, within MASK_EDIT_MAX_PIXELS.

    A base within the limit is sent as stored, with its mask, when the mask has the same size. A larger base is scaled
    down, keeping its aspect ratio, and re-encoded as PNG; the mask is scaled to the same size and made binary again. A
    mask of a different size is likewise scaled to the base. Only the request changes; stored originals stay untouched.
    """
    import base64
    import io
    import math
    from PIL import Image, ImageOps

    def decode(media):
        image = Image.open(io.BytesIO(base64.b64decode(media['data'], validate=True)))
        image.load()
        return image

    def encode(image):
        buffer = io.BytesIO()
        image.save(buffer, format='PNG')
        return {'mimeType': 'image/png', 'data': base64.b64encode(buffer.getvalue()).decode()}

    raw = decode(base)
    # exif_transpose always returns a copy, so whether the base needs turning is read from its Orientation tag.
    rotated = raw.getexif().get(0x0112, 1) not in (None, 1)
    oriented = ImageOps.exif_transpose(raw) if rotated else raw
    width, height = oriented.size
    size = (width, height)
    if width * height > MASK_EDIT_MAX_PIXELS:
        scale = math.sqrt(MASK_EDIT_MAX_PIXELS / (width * height))
        size = (max(1, math.floor(width * scale)), max(1, math.floor(height * scale)))
    painted = decode(mask)
    if size == raw.size and not rotated and painted.size == size:
        return base, mask
    if size != oriented.size or rotated:
        if oriented.mode not in ('RGB', 'RGBA'):
            oriented = oriented.convert('RGBA' if 'A' in oriented.getbands() or 'transparency' in oriented.info else 'RGB')
        base = encode(oriented.resize(size, Image.Resampling.LANCZOS) if size != oriented.size else oriented)
    if painted.size != size:
        luminance = painted.convert('L').resize(size, Image.Resampling.BILINEAR)
        mask = encode(luminance.point(lambda value: 255 if value > 127 else 0).convert('RGB'))
    return base, mask


def build_payload(input, env=None):
    task = input.get('task')
    mask_edit = input.get('maskEdit')
    layers = input.get('layers')
    if mask_edit:
        # Hard mask editing pins output dimensions to BASE_IMAGE; imageSize/aspectRatio are omitted.
        image_config = {'imageOutputOptions': {'mimeType': 'image/png'}}
    elif task == 'UPSCALE':
        image_config = {'task': 'UPSCALE', 'imageSize': input.get('imageSize') or '2K'}
    elif task == 'SVG_LAYERING':
        image_config = {'task': 'SVG_LAYERING', 'aspectRatio': input.get('aspectRatio') or '1:1',
                        'imageSize': input.get('imageSize') or '2K'}
    else:
        image_config = {'aspectRatio': input.get('aspectRatio') or '1:1', 'imageSize': input.get('imageSize') or '1K'}
        if layers:
            # Official NB3 docs: leave background unset/AUTO for raster decomposition (forcing transparent makes Layer 0
            # transparent too) and request PNG output via imageOutputOptions.mimeType.
            image_config['imageOutputOptions'] = {'mimeType': 'image/png'}
    config = {'responseModalities': ['TEXT', 'IMAGE'], 'imageConfig': image_config}
    model = definition(input.get('modelDisplay'))
    if type(input.get('seed')) in (int, float) and not (model['providerModelId'] in VERTEX_NO_SEED and google_genai.is_vertex(env)):
        config['seed'] = input['seed']
    from .gemini_options import apply_options
    options = input.get('options') or {}
    apply_options(config, options)
    if mask_edit and image_config.get('background') in ('AUTO', 'OPAQUE'):
        # The output keeps BASE_IMAGE's pixels outside the mask, so the default background choice (composer 'auto',
        # MCP 'opaque') stays out of the request; mask edits then send the imageConfig that succeeded in production.
        image_config.pop('background')
    # Nano Banana 3 defaults to lossless PNG; only an explicit 'auto' leaves the format to the provider.
    # Upscale and SVG layering keep their own provider-defined outputs.
    if ('format' in (capability(model['name'], 'generationControls', None) or {}) and 'format' not in options
            and task not in ('UPSCALE', 'SVG_LAYERING')):
        image_config.setdefault('imageOutputOptions', {'mimeType': 'image/png'})
    parts = [*(input.get('mediaParts') or []),
             *build_parts(input['assembled'], model['name'], mask_edit=mask_edit, task=task, layers=layers)]
    body = {'contents': [{'role': 'user', 'parts': parts}], 'generationConfig': config}
    if options.get('youtubeUrl'):
        body['contents'][0]['parts'].insert(0, {'fileData': {'mimeType': 'video/mp4', 'fileUri': options['youtubeUrl']}})
    if options.get('systemInstruction'):
        body['systemInstruction'] = {'parts': [{'text': options['systemInstruction']}]}
    search = options.get('search', 'off')
    if search != 'off':
        types = {}
        if search in ('web', 'webAndImage'):
            types['webSearch'] = {}
        if search in ('image', 'webAndImage'):
            types['imageSearch'] = {}
        body['tools'] = [{'googleSearch': {'searchTypes': types}}]
    return body


# Rate limit and overload reject the request before any generation, so nothing was billed.
UNPROCESSED_STATUSES = frozenset({429, 503})
# Nano Banana 3 has no fixed quota to raise; its busy answers come back within seconds and interleave with successes
# (investigation 2026-12-14), so it waits and retries in the same paid claim. The wait holds the worker slot,
# so the whole schedule stays near 20 seconds and inside the job deadline.
BUSY_RETRY_MODELS = frozenset({'gemini-nano-banana-3'})
BUSY_RETRY_BACKOFF_MS = (2000, 5000, 12000)
BUSY_RETRY_JITTER = 0.2
BUSY_RETRY_BUDGET_MS = 24000


def busy_retry_delay_ms(retry, text, waited_ms, signal):
    """The wait before busy retry number ``retry`` (from 0), or None when no retry fits."""
    if retry >= len(BUSY_RETRY_BACKOFF_MS) or signal.cancelled.is_set():
        return None
    delay = round(max(BUSY_RETRY_BACKOFF_MS[retry] * (1 + random.uniform(0, BUSY_RETRY_JITTER)), retry_delay_ms(text) or 0))
    if waited_ms + delay > BUSY_RETRY_BUDGET_MS or delay / 1000 >= signal.deadline - time.monotonic():
        return None
    return delay


def post_retrying_busy(send, failure, signal, *, retry):
    """The answer to one paid POST. ``send()`` puts it on the wire; ``failure(answer)`` is the error, with its
    provider record, for an answer that is not ok. With ``retry``, an unbilled busy answer is waited out and sent
    again in the same paid claim; otherwise, and once no retry fits, it fails now with the busy state."""
    from apps.generation.services import paid_guard
    attempt, waited_ms, busy, delay = 0, 0, None, None
    prior = signal.request_started
    while True:
        admitted = signal.requests_admitted
        if busy is not None:
            signal.request_started = prior
        try:
            if busy is not None:
                signal.wait(delay)
            response = send()
        except Exception as error:
            if busy is None or (signal.requests_admitted > admitted
                                and getattr(error, 'may_have_submitted', True) is not False):
                raise
            signal.request_started = True
            raise busy
        signal.request_started = True
        if response.ok:
            return response
        error = failure(response)
        if response.status not in UNPROCESSED_STATUSES:
            raise error
        error.may_have_submitted = False
        error.provider_response['unbilled'] = True
        delay = busy_retry_delay_ms(attempt, response.text, waited_ms, signal) if retry else None
        if delay is None or not paid_guard.unbilled_answer(error.provider_response):
            raise error
        attempt, waited_ms, busy = attempt + 1, waited_ms + delay, error


def generate_image(input, *, transport=None, env=None, signal=None):
    env = os.environ if env is None else env
    credentials = google_genai.auth_headers(env)
    streaming = input.get('imageSize') == '8K'
    url = endpoint(input.get('modelDisplay'), env, streaming=streaming)
    body = build_payload(input, env)
    model = definition(input.get('modelDisplay'))['providerModelId']
    transport = transport or HttpTransport(allowed_hosts=[google_genai.host(env, model)],
        timeout=QUEUE_EXECUTION_DEADLINE_MS // 1000,
        # image-generation guide, Stream 8K and large 4K inline responses (2026-12-14): PNG up to 155 MB
        # before base64 expansion (about 207 MB). Keep the old bound for all existing resolutions.
        max_response_bytes=256 * 1024 * 1024 if streaming else MAX_RESPONSE_BYTES)
    signal = signal or Cancellation()
    signal.check()
    response = post_retrying_busy(
        lambda: transport.request('POST', url, headers={'Content-Type': 'application/json', **credentials}, body=body,
                                  signal=signal),
        lambda answer: ProviderError(f'Gemini image error ({answer.status}): {answer.text[:400]}', status=answer.status,
                                     provider_response=provider_errors.capture('gemini', phase='create', status=answer.status,
                                                                               body=answer.text, headers=answer.headers)),
        signal, retry=model in BUSY_RETRY_MODELS)
    result = response.json()
    if streaming:
        result = merge_stream(result)
    candidate = (result.get('candidates') or [{}])[0]
    parts = (candidate.get('content') or {}).get('parts') or []
    images = all_images(parts)
    if not images:
        # A 200 is billed; never re-submit it automatically.
        raise ProviderError(f"Gemini returned no image ({candidate.get('finishReason') or 'no candidates'}).",
                            provider_response=no_image_record(result, candidate))
    if input.get('task') == 'SVG_LAYERING':
        svg = next((img for img in images if 'svg' in (img.get('mimeType') or '').lower()), None)
        raster = next((img for img in reversed(images) if 'svg' not in (img.get('mimeType') or '').lower()), None)
        if raster is None:
            # A 200 is billed; never re-submit it automatically.
            raise ProviderError('Gemini SVG_LAYERING returned no raster preview image.',
                                provider_response=no_image_record(result, candidate))
        return {'base64': raster['data'], 'mimeType': raster.get('mimeType') or 'image/png',
                **({'svgBase64': svg['data']} if svg else {}),
                'responseBytes': len(response.body)}
    if input.get('layers') and len(images) > 1:
        base, extra = images[0], images[1:]
        return {'base64': base['data'], 'mimeType': base.get('mimeType') or 'image/png',
                'layers': [{'base64': img['data'], 'mimeType': img.get('mimeType') or 'image/png', 'zIndex': idx}
                           for idx, img in enumerate(extra)],
                'responseBytes': len(response.body)}
    from .gemini_options import grounding_sources, grounding_supports, search_entry_point, wants_text
    image = images[-1]
    output = {'base64': image['data'], 'mimeType': image.get('mimeType') or 'image/png', 'responseBytes': len(response.body)}
    parts = (candidate.get('content') or {}).get('parts') or []
    answer_images = [part['inlineData'] for part in parts
                     if isinstance(part.get('inlineData'), dict) and part['inlineData'].get('data') and not part.get('thought')]
    options = input.get('options') or {}
    if len(answer_images) > 1:
        output['images'] = answer_images
    if wants_text(options):
        output.update(text='\n'.join(part['text'] for part in parts if isinstance(part.get('text'), str) and not part.get('thought')),
            thoughtSummaries=[part['text'] for part in parts if isinstance(part.get('text'), str) and part.get('thought')])
    if options.get('search', 'off') != 'off':
        output.update(groundingSources=grounding_sources(candidate), groundingSupports=grounding_supports(candidate),
                      searchEntryPoint=search_entry_point(candidate))
    return output


def all_images(parts):
    """All non-thought inlineData image/SVG parts in response order."""
    return [part['inlineData'] for part in parts if isinstance(part, dict) and not part.get('thought')
            and isinstance(part.get('inlineData'), dict) and part['inlineData'].get('data')]


def final_image(parts):
    """The answer image of a response: the last image part not marked ``thought``.

    The Gemini 3 image models think before they answer, and Vertex AI returns the thinking: text and a low-resolution
    draft image marked ``"thought": true``, then the answer image at the requested size (live 2026-12-05: Pro 2K 21:9 sent
    a 1584x672 thought image, then 3168x1344; 2.1 4K 3:4 sent 896x1200, then 3584x4800). A thought image is never the
    output, so a response holding only thought images has no image. One job asks for one image; if a response ever
    holds several answer images, the last is the model's final one."""
    images = all_images(parts)
    return images[-1] if images else None


def no_image_record(result, candidate):
    """Why a billed 200 carried no image: the prompt block reason or the candidate's finish reason, and how many thought
    images it held, never its parts."""
    feedback = result.get('promptFeedback') if isinstance(result.get('promptFeedback'), dict) else {}
    parts = (candidate.get('content') or {}).get('parts') or []
    thoughts = sum(1 for part in parts if isinstance(part, dict) and part.get('thought') and isinstance(part.get('inlineData'), dict))
    summary = {key: value for key, value in {'finishReason': candidate.get('finishReason'), 'finishMessage': candidate.get('finishMessage'),
               'safetyRatings': candidate.get('safetyRatings'), 'promptFeedback': feedback or None,
               'thoughtImages': thoughts}.items() if value}
    return provider_errors.capture('gemini', phase='create', status=200, body=json.dumps(summary),
                                   code=feedback.get('blockReason') or candidate.get('finishReason') or 'NO_CANDIDATES',
                                   message=candidate.get('finishMessage') or feedback.get('blockReasonMessage') or '',
                                   request_id=result.get('responseId') if isinstance(result.get('responseId'), str) else None)


def merge_stream(chunks):
    """REST streamGenerateContent without alt=sse returns a JSON array of GenerateContentResponse."""
    if not isinstance(chunks, list):
        raise ProviderError('Gemini streaming response is not an array.')
    result, candidate, parts = {}, {}, []
    for chunk in chunks:
        result.update({key: value for key, value in chunk.items() if key != 'candidates'})
        incoming = (chunk.get('candidates') or [{}])[0]
        parts.extend((incoming.get('content') or {}).get('parts') or [])
        candidate.update({key: value for key, value in incoming.items() if key != 'content'})
    candidate['content'] = {'parts': parts}
    result['candidates'] = [candidate]
    return result
