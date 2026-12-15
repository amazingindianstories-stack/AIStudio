"""Documented image generation controls, shared by admission and provider payloads.

Vertex reference: docs.cloud.google.com/gemini/platform/models/guides/gemini-nano-banana-3,
sections Choose image resolution and dimensions, Thinking levels (read 2026-12-14).
"""
import math
from apps.generation.model_registry import capability

REFERENCE_FILE_TYPES = ('application/pdf', 'text/plain', 'video/mp4', 'video/quicktime', 'video/webm', 'video/x-m4v')
MAX_REFERENCE_FILES = 20
MAX_REFERENCE_VIDEOS = 10
# Inline base64 in one request body, held by a 2 GB generation worker next to an 8K response.
REFERENCE_FILE_BYTES = 100 * 1024 * 1024
SEARCH_ENTRY_POINT_CHARS = 200000


def whole(value):
    # The shared JavaScript-compatible JSON decoder represents JSON numbers as floats.
    return type(value) in (int, float) and math.isfinite(value) and value == int(value)


def options_for(model, body):
    """Validate only capabilities explicitly offered by the selected model. Omission preserves old payloads."""
    limits = capability(model, 'generationControls', None)
    if not limits:
        if body.get('imageGenerationOptions'):
            raise ValueError('This model does not support advanced image generation controls.')
        return {}
    options = body.get('imageGenerationOptions', {})
    if not isinstance(options, dict):
        raise ValueError('imageGenerationOptions must be an object.')
    unknown = set(options) - set(limits) - {'background'}
    if unknown:
        raise ValueError('Unsupported image generation options: ' + ', '.join(sorted(unknown)))
    result = {}
    for key, value in options.items():
        if key == 'background':
            if value not in capability(model, 'backgrounds', []):
                raise ValueError('Unsupported image background.')
        elif key == 'dimensions':
            if not isinstance(value, dict) or set(value) != {'width', 'height'}:
                raise ValueError('Custom dimensions require width and height.')
            width, height = value['width'], value['height']
            if (not whole(width) or not whole(height) or width <= 0 or height <= 0
                    or not 262144 <= width * height <= 4194304 or not 1/8 <= width/height <= 8):
                raise ValueError('Custom dimensions require 262144 to 4194304 pixels and an aspect ratio from 1:8 to 8:1.')
        elif key == 'youtubeUrl':
            from urllib.parse import urlsplit, parse_qs
            import re
            if not isinstance(value, str):
                raise ValueError('YouTube reference must be a video URL.')
            parsed = urlsplit(value)
            identifier = parsed.path[1:] if parsed.hostname == 'youtu.be' else parse_qs(parsed.query).get('v', [''])[0]
            if (parsed.scheme != 'https' or parsed.hostname not in ('youtu.be', 'www.youtube.com', 'youtube.com')
                    or parsed.username or parsed.password or not re.fullmatch(r'[A-Za-z0-9_-]{11}', identifier)):
                raise ValueError('Use a public HTTPS YouTube video URL.')
            value = 'https://www.youtube.com/watch?v=' + identifier
        elif key == 'systemInstruction':
            if not isinstance(value, str) or len(value) > 10000:
                raise ValueError('System instruction must be text of at most 10000 characters.')
        elif key == 'maxOutputTokens':
            if not whole(value) or not 1 <= value <= 65536:
                raise ValueError('Output token limit must be a whole number from 1 to 65536.')
        elif key == 'compressionQuality':
            if not whole(value) or not 0 <= value <= 100:
                raise ValueError('JPEG compression quality must be a whole number from 0 to 100.')
        elif value not in limits[key] or type(value) is not type(limits[key][0]):
            raise ValueError(f'Unsupported {key}.')
        if key == 'dimensions':
            value = {axis: int(dimension) for axis, dimension in value.items()}
        elif key in ('maxOutputTokens', 'compressionQuality'):
            value = int(value)
        result[key] = value
    background = body.get('imageBackground')
    if background is not None:
        if background not in capability(model, 'backgrounds', []):
            raise ValueError('Unsupported image background.')
        result['background'] = background
    if result.get('background') == 'transparent' and result.get('format') == 'jpeg':
        raise ValueError('Transparent backgrounds require PNG output.')
    if 'compressionQuality' in result and result.get('format') != 'jpeg':
        raise ValueError('Compression quality applies only to JPEG output.')
    return result


def advanced_request(options, image_size):
    """Any control beyond the default background, or 8K: such a request runs once, never as a best-of batch."""
    return image_size == '8K' or any(key != 'background' or value != 'auto' for key, value in options.items())


def wants_text(options):
    """Only an explicit text response, thinking summaries or grounding keep the response text."""
    return options.get('responseMode') == 'textAndImage' or options.get('includeThoughts') is True or options.get('search', 'off') != 'off'


def apply_options(config, options):
    """REST names follow the image-generation, transparent-images and grounding guides."""
    image = config['imageConfig']
    if options.get('dimensions'):
        image['imageSize'] = '{width}x{height}'.format(**options['dimensions'])
        image.pop('aspectRatio', None)
    if options.get('automaticAspect'):
        image.pop('aspectRatio', None)
    if options.get('background'):
        image['background'] = options['background'].upper()
    output_format = 'png' if options.get('background') == 'transparent' else options.get('format')
    if output_format and output_format != 'auto':
        image['imageOutputOptions'] = {'mimeType': 'image/' + output_format}
        if 'compressionQuality' in options:
            image['imageOutputOptions']['compressionQuality'] = options['compressionQuality']
    for key in ('personGeneration', 'prominentPeople'):
        if key in options:
            image[key] = options[key]
    for key in ('thinkingLevel', 'includeThoughts'):
        if key in options:
            config.setdefault('thinkingConfig', {})[key] = options[key]
    if 'maxOutputTokens' in options:
        config['maxOutputTokens'] = options['maxOutputTokens']
    if options.get('responseMode') == 'image':
        config['responseModalities'] = ['IMAGE']
    if 'mediaResolution' in options:
        config['mediaResolution'] = options['mediaResolution']


def grounding_sources(candidate):
    """Expose containing-page links, never image file URLs."""
    from urllib.parse import urlsplit
    metadata = candidate.get('groundingMetadata') or {}
    sources = []
    for index, chunk in enumerate(metadata.get('groundingChunks') or []):
        source = chunk.get('web') or chunk.get('image') or {}
        url = source.get('uri') or source.get('sourceUri')
        if not isinstance(url, str):
            continue
        parsed = urlsplit(url)
        if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
            continue
        sources.append({'chunkIndex': index, 'url': url, 'title': str(source.get('title') or parsed.hostname)[:500],
                        'type': 'image' if 'image' in chunk else 'web'})
    return sources


def reference_files_for(model, body, actor_id):
    """Only the actor's durable READY uploads, never arbitrary URLs or persisted binary data."""
    refs = body.get('imageReferenceFiles') or []
    if not refs:
        return []
    if not capability(model, 'multimodalImageInputs', False):
        raise ValueError('This model does not support video or document image references.')
    if not isinstance(refs, list) or len(refs) > MAX_REFERENCE_FILES:
        raise ValueError(f'Attach at most {MAX_REFERENCE_FILES} video and document references.')
    from apps.media.models import UploadSession
    from apps.media.keys import media_key_from_ref
    from apps.media.uploads import resolve_ready_upload
    result, videos, total = [], 0, 0
    for ref in refs:
        key = media_key_from_ref(ref) if isinstance(ref, str) else None
        row = UploadSession.objects.filter(key=key, actor_id=actor_id).first() if key else None
        if not row:
            raise ValueError('Video and document references must be your own ready uploads.')
        row = resolve_ready_upload(actor_id, str(row.id), purposes=('document-reference', 'video-reference'))
        mime = row.content_type
        if mime not in REFERENCE_FILE_TYPES:
            raise ValueError('Image generation accepts PDF, plain text, MP4, MOV and WebM references.')
        videos += int(mime.startswith('video/'))
        total += row.byte_size
        result.append('/api/media/' + row.key)
    if videos > MAX_REFERENCE_VIDEOS or total > REFERENCE_FILE_BYTES:
        raise ValueError(f'Use at most {MAX_REFERENCE_VIDEOS} videos and {REFERENCE_FILE_BYTES // (1024 * 1024)} MiB '
                         'of video/document references per image request.')
    return result


def search_entry_point(candidate):
    """Google's Search Suggestions markup, which grounded results must display; the UI renders it only in a sandbox."""
    rendered = ((candidate.get('groundingMetadata') or {}).get('searchEntryPoint') or {}).get('renderedContent')
    return rendered if isinstance(rendered, str) and 0 < len(rendered) <= SEARCH_ENTRY_POINT_CHARS else None


def grounding_supports(candidate):
    metadata = candidate.get('groundingMetadata') or {}
    known = {source['chunkIndex'] for source in grounding_sources(candidate)}
    supports = []
    for support in metadata.get('groundingSupports') or []:
        text = (support.get('segment') or {}).get('text')
        indices = support.get('groundingChunkIndices') or []
        if isinstance(text, str):
            supports.append({'text': text, 'sourceIndices': [index for index in indices if type(index) is int and index in known]})
    return supports
