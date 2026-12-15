"""Single-submit Seedream image adapter and exact reference/dimension rules."""
import os
import re
from apps.generation.model_registry import capability, model_definition, provider_model_id
from apps.generation.references import asset_slugs, mention_indices, TAG, FLAGS, TOKEN_END, image_typo, reference_warnings
from apps.generation import provider_errors
from apps.integrations.transport import HttpTransport, ProviderError, required_key

AMBIGUOUS_MESSAGE = 'Seedream connection ended without a confirmed result. The request may have been charged; it was not resubmitted.'
NO_RESULT_MESSAGE = 'Seedream returned no valid single-image result. The request was not resubmitted.'
DOWNLOAD_FAILED_MESSAGE = 'Seedream produced an image but download failed. The request was not resubmitted.'

SEEDREAM_SIZES = {
    '1K': {'1:1': '1024x1024', '4:3': '1152x864', '3:4': '864x1152', '16:9': '1424x800', '9:16': '800x1424', '3:2': '1248x832', '2:3': '832x1248', '21:9': '1568x672'},
    '1.5K': {'1:1': '1536x1536', '4:3': '1792x1344', '3:4': '1344x1792', '16:9': '2048x1152', '9:16': '1152x2048', '3:2': '1872x1248', '2:3': '1248x1872', '21:9': '2352x1008'},
    '2K': {'1:1': '2048x2048', '4:3': '2368x1776', '3:4': '1776x2368', '16:9': '2816x1584', '9:16': '1584x2816', '3:2': '2496x1664', '2:3': '1664x2496', '21:9': '3136x1344'},
}


DEFAULT_MODEL = 'seedream-5-pro'


def seedream_name(model=None):
    return (model_definition(model or DEFAULT_MODEL) or {}).get('name', 'Seedream 5.0 Pro')


def seedream_size(resolution='2K', aspect_ratio='1:1', model=None):
    size = SEEDREAM_SIZES.get(resolution, {}).get(aspect_ratio)
    if size is None:
        raise ValueError(f'{seedream_name(model)} requires 1K, 1.5K, or 2K and a supported aspect ratio.')
    return size


def resolve_seedream_references(prompt, assets=None, uploads=None, model=None):
    assets = assets or []
    uploads = [] if uploads is None else uploads
    if not isinstance(uploads, list) or any(not isinstance(value, str) or not value for value in uploads):
        raise ValueError('Invalid reference images. Upload the images again.')
    groups = []
    for slug in asset_slugs(re.sub(r'@img[0-9]+\b', '', prompt, flags=FLAGS)):
        asset = next((value for value in assets if value['slug'].lower() == slug), None)
        if not asset and image_typo(slug):
            continue
        if not asset or not asset.get('images'):
            raise ValueError(f'Missing reference @{slug}. Attach the asset or remove its tag.')
        role = f"{asset['kind']}: {asset['name']}" + (' — ' + asset['description'] if asset.get('description') else '')
        groups.append({'tag': slug, 'refs': asset['images'], 'role': role})
    tagged = mention_indices(prompt)
    tagged = [n for n in tagged if n <= len(uploads)]
    for n in tagged or range(1, len(uploads) + 1):
        groups.append({'tag': f'img{n}', 'refs': [uploads[n-1]], 'role': 'use as instructed in the prompt'})
    references, names, legend = [], {}, []
    for group in groups:
        labels = []
        for value in group['refs']:
            references.append(value)
            labels.append(f'image {len(references)}')
        images = ', '.join(labels)
        names[group['tag']] = images
        legend.append(images + ': ' + group['role'])
    if len(references) > 10:
        raise ValueError(f'{seedream_name(model)} accepts at most 10 resolved images; this prompt resolves to {len(references)}. Reduce uploads or named asset images.')
    rewritten = re.sub(r'@img([1-9][0-9]*)' + TOKEN_END, lambda m: names.get(f'img{int(m[1])}', m[0]), prompt, flags=FLAGS)
    rewritten = TAG.sub(lambda m: names.get(m[1].lower(), m[0]), rewritten)
    if legend:
        rewritten = "References:\n" + '\n'.join(legend) + "\nFollow the user's editing instructions, including any requested changes to the references.\n\n" + rewritten
    result = {'references': references, 'prompt': rewritten}
    warnings = reference_warnings(prompt, uploads, assets)
    if warnings:
        result['warnings'] = warnings
    return result


def seedream_payload(input, env=None):
    if not input.get('prompt', '').strip():
        raise ValueError('Prompt is required.')
    references = input.get('references', [])
    if len(references) > 10:
        raise ValueError('Seedream accepts at most 10 references.')
    model = input.get('model') or DEFAULT_MODEL
    if input.get('layers'):
        return layer_payload(input, model, env)
    payload = {'model': provider_model_id(model, env), 'prompt': input['prompt'],
               'size': seedream_size(input.get('resolution', '2K'), input.get('aspectRatio', '1:1'), model),
               'response_format': 'url', 'output_format': 'png', 'watermark': False,
               'optimize_prompt_options': {'mode': 'standard'}}
    backgrounds = capability(model, 'backgrounds', [])
    if backgrounds:
        # Only models that document `background` take it; transparent needs PNG output, which is always sent.
        background = input.get('background') or 'opaque'
        if background not in backgrounds:
            raise ValueError(f'{seedream_name(model)} background must be {" or ".join(backgrounds)}.')
        payload['background'] = background
    if references:
        payload['image'] = references
    return payload


def layer_payload(input, model, env=None):
    """Seedream 5.5 layer decomposition: one source image, a base image plus layers back. `background` is rejected by
    the API for this mode, and layers are always PNG, so neither is sent."""
    limits = capability(model, 'layerDecomposition', None)
    if limits is None:
        raise ValueError(f'{seedream_name(model)} does not support layer decomposition.')
    references = input.get('references', [])
    if len(references) != 1:
        raise ValueError('Layer decomposition takes exactly one source image.')
    options = input['layers']
    maximum = options.get('maxImages', limits['defaultImages'])
    if type(maximum) not in (int, float) or not limits['minImages'] <= maximum <= limits['maxImages'] or maximum != int(maximum):
        raise ValueError(f'Layer decomposition max images must be {limits["minImages"]} to {limits["maxImages"]}.')
    resolution = input.get('resolution') or '2K'
    if resolution not in capability(model, 'resolutions', []):
        raise ValueError(f'{seedream_name(model)} layer decomposition requires 1K, 1.5K, or 2K.')
    return {'model': provider_model_id(model, env), 'prompt': input['prompt'], 'image': references[0],
            'size': resolution, 'layer_decomposition': True,
            'layer_decomposition_options': {'max_images': int(maximum), 'text_recognition': bool(options.get('textRecognition'))},
            'response_format': 'url', 'output_format': 'png', 'watermark': False}


def parse_layers(data):
    """Order the response items into the base image (lowest z_index, else first) and its layers; every item needs an
    https URL. Returns [(item, url)] with the base first."""
    items = [item for item in data if isinstance(item, dict)]
    if len(items) != len(data) or len(items) < 1:
        return None
    urls = [item.get('url') for item in items]
    if any(not isinstance(url, str) or not url.startswith('https://') for url in urls):
        return None
    indices = [item.get('z_index') for item in items]
    order = sorted(range(len(items)), key=lambda i: (indices[i] if type(indices[i]) is int else i, i))
    return [(items[i], urls[i]) for i in order]


def _generate_image(input, *, transport=None, env=None, signal=None, fetcher=None):
    env = os.environ if env is None else env
    key = required_key(env, 'ARK_API_KEY', 'Seedream is not configured: ARK_API_KEY is missing or redacted.')
    payload = seedream_payload(input, env)
    name = seedream_name(input.get('model'))
    # Seedream renders can take minutes; the default 60 s timeout cut off accepted work.
    transport = transport or HttpTransport(allowed_hosts=['ark.ap-southeast.bytepluses.com'], timeout=SEEDREAM_TIMEOUT_SECONDS)
    endpoint = env.get('ARK_BASE_URL', 'https://ark.ap-southeast.bytepluses.com/api/v3').rstrip('/')
    try:
        response = transport.request('POST', endpoint + '/images/generations',
            headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}, body=payload, signal=signal)
    except Exception as error:
        if signal:
            signal.check()
        code = getattr(error, 'code', None)
        record = provider_errors.local('seedream', code or 'ambiguous_submission', str(error) or type(error).__name__,
            phase='create')
        if getattr(error, 'may_have_submitted', True) is False:
            raise ProviderError(str(error), code=code or 'provider_error', provider_response=record, may_have_submitted=False) from error
        raise ProviderError(AMBIGUOUS_MESSAGE, code='ambiguous_submission', provider_response=record) from error
    try:
        result = response.json()
    except ValueError:
        result = None
    if not response.ok or (result or {}).get('error'):
        code = re.sub(r'[^a-zA-Z0-9_.-]', '', str(((result or {}).get('error') or {}).get('code', 'provider_error')))[:100]
        message = (f'Enable {name} in this account’s ModelArk console.' if code == 'ModelNotOpen' else
                   'Seedream rate limit reached. Try again later.' if response.status == 429 else
                   'Seedream authentication or model access failed.' if response.status in (401, 403) else
                   'Seedream rejected the request. Check reference files and content requirements.')
        raise ProviderError(f'{message} ({response.status}, {code})', code=code, status=response.status,
                            provider_response=provider_errors.capture('seedream', phase='create', status=response.status,
                                                                      body=response.text, headers=response.headers))
    data = (result or {}).get('data') or []
    if callable(input.get('onUsage')):
        # Reported before anything else can fail: from here the call is billed for what it generated.
        input['onUsage'](response_usage(result, payload))
    if payload.get('layer_decomposition'):
        return _download_layers(data, response, signal, fetcher)
    url = data[0].get('url') if len(data) == 1 and isinstance(data[0], dict) else None
    if not isinstance(url, str) or not url.startswith('https://'):
        raise ProviderError(NO_RESULT_MESSAGE, provider_response=provider_errors.local(
            'seedream', 'no_result', NO_RESULT_MESSAGE, phase='create', status=response.status, body=response.text,
            headers=response.headers))
    if signal:
        signal.check()
    if fetcher is None:
        from apps.integrations.remote import IMAGE_RESULT_MAX_BYTES, get_media_fetcher
        fetcher = get_media_fetcher(signal=signal, max_bytes=IMAGE_RESULT_MAX_BYTES)
    try:
        content = fetcher(url)
    except Exception as error:
        if signal:
            signal.check()
        raise ProviderError(DOWNLOAD_FAILED_MESSAGE, code='output_download_failed', provider_response=provider_errors.local(
            'seedream', 'output_download_failed', str(error) or type(error).__name__, phase='download')) from error
    if signal:
        signal.check()
    return content[0] if isinstance(content, tuple) else content


def response_usage(result, payload):
    """What ModelArk bills one images call for (apps.generation.provider_cost.seedream_usage_cost): the generated image
    count it reports (usage.generated_images), each returned image's size, the size requested and the inputs sent."""
    usage = (result or {}).get('usage')
    generated = usage.get('generated_images') if isinstance(usage, dict) else None
    data = (result or {}).get('data')
    items = [item for item in data if isinstance(item, dict) and item.get('url')] if isinstance(data, list) else []
    images = payload.get('image')
    return {'generatedImages': generated if type(generated) is int else None,
            'sizes': [item.get('size') if isinstance(item.get('size'), str) else None for item in items],
            'requestedSize': payload.get('size'),
            'inputs': len(images) if isinstance(images, list) else 1 if images else 0}


def _download_layers(data, response, signal, fetcher):
    """{'base': bytes, 'layers': [{content, zIndex, size, boundingBox, textRecognition?}]}; the base is the lowest layer."""
    parsed = parse_layers(data)
    if not parsed or len(parsed) < 2:
        raise ProviderError(NO_RESULT_MESSAGE, provider_response=provider_errors.local(
            'seedream', 'no_result', NO_RESULT_MESSAGE, phase='create', status=response.status, body=response.text,
            headers=response.headers))
    if fetcher is None:
        from apps.integrations.remote import IMAGE_RESULT_MAX_BYTES, get_media_fetcher
        fetcher = get_media_fetcher(signal=signal, max_bytes=IMAGE_RESULT_MAX_BYTES)
    downloaded = []
    for item, url in parsed:
        if signal:
            signal.check()
        try:
            content = fetcher(url)
        except Exception as error:
            if signal:
                signal.check()
            raise ProviderError(DOWNLOAD_FAILED_MESSAGE, code='output_download_failed', provider_response=provider_errors.local(
                'seedream', 'output_download_failed', str(error) or type(error).__name__, phase='download')) from error
        downloaded.append((item, content[0] if isinstance(content, tuple) else content))
    if signal:
        signal.check()
    layers = []
    for item, content in downloaded[1:]:
        layer = {'content': content, 'zIndex': item.get('z_index'), 'size': item.get('size')}
        if isinstance(item.get('bounding_box'), dict):
            layer['boundingBox'] = item['bounding_box']
        if isinstance(item.get('text_recognition'), dict):
            layer['textRecognition'] = item['text_recognition']
        layers.append(layer)
    return {'base': downloaded[0][1], 'layers': layers}


SEEDREAM_TIMEOUT_SECONDS = 30 * 60
_DIAGNOSTIC_CODES = {'ambiguous_submission', 'request_deadline', 'response_deadline', 'response_deadline_unavailable',
                     'queue_execution_deadline', 'invalid_provider_endpoint', 'output_download_failed', 'provider_error', 'ModelNotOpen',
                     'connect_failed', 'dns_capacity_busy', 'dns_failed'}


def failure_diagnostic(error, elapsed):
    """Bounded, secret-free description of a failed Seedream call for operators."""
    chain, seen, node = [], set(), error
    while node is not None and id(node) not in seen and len(chain) < 4:
        seen.add(id(node))
        name = type(node).__name__
        code = getattr(node, 'code', None)
        chain.append({'class': name if name.isidentifier() and len(name) <= 80 else 'Exception',
                      'code': code if code in _DIAGNOSTIC_CODES else 'OTHER'})
        node = node.__cause__
    return {'event': 'SEEDREAM_OPERATIONAL_FAILURE', 'elapsed_seconds': round(elapsed, 3), 'causes': chain}


def generate_image(*args, **kwargs):
    import json
    import time
    started = time.monotonic()
    try:
        return _generate_image(*args, **kwargs)
    except Exception as error:
        try:
            print(json.dumps(failure_diagnostic(error, time.monotonic() - started)), flush=True)
        except Exception:
            pass  # diagnostics never change the provider lifecycle
        raise
