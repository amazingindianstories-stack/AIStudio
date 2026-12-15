"""Vertex NB3 stateful images. Each stored turn has an independent seven-day TTL.

Wire contract: cloud.google.com/gemini/platform/models/capabilities/interactions/developer-guide
(read 2026-12-14). Only create is paid; lifecycle requests never create work. Create retries an unbilled busy
answer in place, as gemini.generate_image does.
"""
import re
import os
from urllib.parse import quote

from apps.generation import provider_errors
from apps.generation.services.deadline import Cancellation
from apps.integrations.transport import HttpTransport, ProviderError
from . import gemini, omni

TTL_MS = 7 * 24 * 60 * 60 * 1000
RESPONSE_LIMIT = 256 * 1024 * 1024
# A chained GET returns every turn's inputs and outputs inline. The margin covers a new turn's text and thoughts.
CHAIN_BUDGET = RESPONSE_LIMIT - 32 * 1024 * 1024
LARGEST_8K_BYTES = 155 * 1000 * 1000
SESSION_TOO_LARGE = 'This image session grew too large to retrieve. Generate a new image to continue.'
SESSION_RESEED = 'This image session grew too large to continue. Your next refinement will start a fresh session from this image.'


def uses_session(item):
    return bool((getattr(item, 'submission_input', None) or {}).get('interactionSession'))


def output_bytes(resolution, options):
    """Worst-case inline (base64) size of one image turn: uncompressed RGBA, or the guide's largest PNG per preset."""
    if options.get('dimensions'):
        raw = options['dimensions']['width'] * options['dimensions']['height'] * 4
    else:
        raw = LARGEST_8K_BYTES // {'8K': 1, '4K': 4, '2K': 16, '1080p': 16}.get(resolution, 64)
    return raw * 4 // 3


def followup_session(parent, resolution, options):
    """Chain only while the parent's measured retrieval, which echoes every ancestor input and output, plus this
    turn's output stays retrievable. Otherwise send the parent's image into a new session, or into a single
    generateContent turn when even that session could not be retrieved. A follow-up whose retrieval already proved
    too large (interactionOversize) is never retried the same way."""
    turn = output_bytes(resolution, options)
    usage = getattr(parent, 'provider_usage', None) or {}
    measured, oversize = usage.get('interactionBytes'), usage.get('interactionOversize')
    if uses_session(parent) and measured and not oversize and measured + turn <= CHAIN_BUDGET:
        return {'interactionSession': True}
    if oversize != 'seed' and 2 * turn <= CHAIN_BUDGET:
        return {'interactionSession': True, 'threadSeed': True}
    return {'interactionSession': False, 'threadSeed': True}


def snake(name):
    return re.sub(r'([A-Z])', lambda match: '_' + match[1].lower(), name)


def lower_fields(value):
    if isinstance(value, dict):
        return {snake(key): lower_fields(part) for key, part in value.items()}
    if isinstance(value, list):
        return [lower_fields(part) for part in value]
    return value.lower() if isinstance(value, str) else value


def build_payload(input, env=None):
    # Share the validated output controls with generateContent, translating only the wire representation.
    source = gemini.build_payload(input, env)
    config = source['generationConfig']
    image = config['imageConfig']
    output = {'type': 'image', 'delivery': 'inline'}
    for old, new in [('aspectRatio', 'aspect_ratio'), ('background', 'background')]:
        if old in image:
            output[new] = image[old].lower() if old == 'background' else image[old]
    size = image.get('imageSize')
    extra = {}
    if size in ('1K', '2K', '4K', '8K'):
        output['image_size'] = size
    elif size:
        extra['image_size'] = size
    options = image.get('imageOutputOptions') or {}
    if options.get('mimeType'):
        output['mime_type'] = options['mimeType']
    if 'compressionQuality' in options:
        extra['image_output_options'] = {'compression_quality': options['compressionQuality']}
    for key in ('task', 'personGeneration', 'prominentPeople'):
        if key in image:
            extra[snake(key)] = image[key].lower()
    generation = lower_fields({key: value for key, value in config.items() if key not in ('imageConfig', 'seed', 'responseModalities', 'thinkingConfig', 'mediaResolution')})
    thinking = config.get('thinkingConfig') or {}
    if 'thinkingLevel' in thinking:
        generation['thinking_level'] = thinking['thinkingLevel'].lower()
    if 'includeThoughts' in thinking:
        generation['thinking_summaries'] = 'auto' if thinking['includeThoughts'] else 'none'
    if extra:
        generation['image_config'] = extra
    content = []
    parts = ([{'text': input['assembled']['instruction']}] if input.get('previousInteractionId') else source['contents'][0]['parts'])
    for part in parts:
        if 'text' in part:
            content.append({'type': 'text', 'text': part['text']})
        else:
            data = part.get('inlineData') or part.get('fileData') or {}
            mime = data.get('mimeType', '')
            entry = {'type': 'image' if mime.startswith('image/') else 'video' if mime.startswith('video/') else 'document', 'mime_type': mime}
            entry.update({'data': data['data']} if 'data' in data else {'uri': data.get('fileUri')})
            if config.get('mediaResolution'):
                entry['resolution'] = config['mediaResolution'].removeprefix('MEDIA_RESOLUTION_').lower()
            if part.get('imageMetadata'):
                entry['annotations'] = [{'type': 'image_metadata', 'reference_type': part['imageMetadata']['referenceType'].lower()}]
            content.append(entry)
    body = {'model': 'gemini-nano-banana-3', 'background': True, 'store': True,
            'input': [{'type': 'user_input', 'content': content}], 'response_format': [output]}
    body['response_modalities'] = [part.lower() for part in config['responseModalities']]
    if generation:
        body['generation_config'] = generation
    if source.get('systemInstruction'):
        body['system_instruction'] = '\n'.join(part['text'] for part in source['systemInstruction']['parts'])
    search = (input.get('options') or {}).get('search', 'off')
    if search != 'off':
        body['tools'] = [{'type': 'google_search', 'search_types':
                         [key for key in ('web_search', 'image_search') if
                          search == 'webAndImage' or search == {'web_search': 'web', 'image_search': 'image'}[key]]}]
    if input.get('previousInteractionId'):
        body['previous_interaction_id'] = input['previousInteractionId']
    return body


def request(method, task_id=None, *, body=None, action=None, env=None, signal=None, transport=None):
    endpoint, headers = omni.authentication(os.environ if env is None else env)
    url = endpoint + ('/' + quote(task_id, safe='') if task_id else '') + ('/' + action if action else '')
    transport = transport or HttpTransport(allowed_hosts=['aiplatform.googleapis.com'], timeout=300,
                                          max_response_bytes=RESPONSE_LIMIT)
    create = method == 'POST' and not action
    if create:
        signal = signal or Cancellation()
    send = lambda: transport.request(method, url, headers={**headers, 'Content-Type': 'application/json'}, body=body, signal=signal)

    def failure(response):
        error = ProviderError(f'NB3 interaction {method} failed ({response.status}).', status=response.status,
                              may_have_submitted=create and response.status not in (400, 429, 503),
                              provider_response=provider_errors.capture('gemini', phase='create', status=response.status,
                                                                        body=response.text, headers=response.headers)
                              if create else None)
        error.terminal = method == 'GET' and response.status in (400, 404, 410)
        return error
    if create:
        response = gemini.post_retrying_busy(send, failure, signal, retry=True)
    else:
        response = send()
        if method == 'DELETE' and response.status in (404, 410):
            return {}
        if not response.ok:
            raise failure(response)
    result = response.json() if response.body else {}
    if method == 'GET':
        result['responseBytes'] = len(response.body)
    return result


def create(input, **kwargs):
    result = request('POST', body=build_payload(input, kwargs.get('env')), **kwargs)
    if not isinstance(result.get('id'), str) or not result['id']:
        raise ProviderError('NB3 returned no interaction receipt.')
    return result


def retrieve(task_id, **kwargs):
    try:
        return request('GET', task_id, **kwargs)
    except ProviderError as error:
        if error.code != 'response_too_large':
            raise
        # A chained GET returns every ancestor turn, so the same oversized response would repeat on every poll.
        failure = ProviderError(SESSION_TOO_LARGE,
                                code='response_too_large', may_have_submitted=False)
        failure.terminal = True
        raise failure from error


def cancel(task_id, **kwargs):
    return request('POST', task_id, action='cancel', **kwargs)


def delete(task_id, **kwargs):
    return request('DELETE', task_id, **kwargs)


def image_result(result):
    # Chained GETs include ancestor steps. Only the current turn's last model output is an answer.
    steps = result.get('steps') or []
    start = next((index for index in range(len(steps) - 1, -1, -1) if steps[index].get('type') == 'user_input'), -1)
    current = steps[start + 1:]
    content = [part for step in current if step.get('type') == 'model_output' for part in step.get('content') or []]
    images = [part for part in content if part.get('type') == 'image' and part.get('data') and not part.get('thought')]
    if not images:
        error = ProviderError('NB3 completed without an inline image.', code='task_failed')
        error.terminal = True
        raise error
    image = images[-1]
    from .gemini_options import grounding_sources, SEARCH_ENTRY_POINT_CHARS
    annotations = [annotation for part in content for annotation in
                   ([part['annotations']] if isinstance(part.get('annotations'), dict) else part.get('annotations') or [])
                   if annotation.get('type') == 'url_citation']
    sources = grounding_sources({'groundingMetadata': {'groundingChunks': [
        {'web': {'uri': entry.get('url'), 'title': entry.get('title')}} for entry in annotations]}})
    suggestions = next((step.get('result', {}).get('search_suggestions') for step in current
                        if step.get('type') == 'google_search_result' and isinstance(step.get('result'), dict)), None)
    return {'base64': image['data'], 'mimeType': image.get('mime_type') or 'image/png', 'responseBytes': result.get('responseBytes'),
            'groundingSources': sources,
            'searchEntryPoint': suggestions if isinstance(suggestions, str) and len(suggestions) <= SEARCH_ENTRY_POINT_CHARS else None,
            'thoughtSummaries': [step['summary']['text'] for step in current if step.get('type') == 'thought'
                                 and isinstance(step.get('summary'), dict) and isinstance(step['summary'].get('text'), str)],
            'images': [{'data': part['data'], 'mimeType': part.get('mime_type') or 'image/png'} for part in images],
            'text': '\n'.join(part['text'] for part in content if part.get('type') == 'text' and part.get('text'))}
