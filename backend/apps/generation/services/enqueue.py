"""Source-compatible enqueue validation and durable generation insertion."""
import logging
import re
import time
from urllib.parse import unquote
import math
import uuid
from django.conf import settings
from django.db import transaction
from apps.admin_dashboard.models import AppSetting, UserLimit
from apps.admin_dashboard.views import LIMITS, parse
from apps.assets import video_limits
from apps.assets.models import Asset
from apps.assets.views import serialize as asset_json
from apps.canvas.serialization import JS_WHITESPACE
from apps.common.javascript import UNDEFINED, truthy, string, utf16_length
from apps.common.leases import now_ms
from apps.common.responses import log_activity
from apps.generation import image_limits
from apps.generation.availability import available
from apps.generation.model_registry import capability, is_provider_model, model_definition, retirement_message
from apps.generation.models import Generation
from apps.projects import visibility
from apps.generation.providers.seedream import seedream_size, resolve_seedream_references
from apps.generation.serialization import camel
from apps.generation.references import asset_slugs, mention_indices, reference_warnings, resolve_references
from apps.library.services.naming import assign_generation_naming
from apps.media.audio_duration import audio_seconds
from apps.media.audio_inputs import MAX_AUDIO_BYTES
from apps.media.images import save_reference_images
from apps.media.keys import is_export_key, media_key_from_ref
from apps.media.storage import get_storage
from . import paid_guard
from .pricing import compute_cost, read_pricing
from .seedream_references import prepare_seedream_references, require_native_image_runtime

logger = logging.getLogger(__name__)


class InvalidRequest(ValueError):
    pass


def integer(value):
    return type(value) in (int,float) and math.isfinite(value) and value == int(value)


def default(value, fallback):
    return value if truthy(value) else fallback


def trim(value):
    value = default(value,'')
    if not isinstance(value,str): raise TypeError('Value does not support trim')
    return value.strip(JS_WHITESPACE)


def clean(values):
    return {key:value for key,value in values.items() if value is not UNDEFINED}


def prompt_limit(user_id=None):
    raw = None
    override = UserLimit.objects.filter(user_id=user_id,key='maxPromptLength').first() if user_id else None
    if override:
        raw = override.value
    else:
        raw = AppSetting.objects.filter(key='maxPromptLength').values_list('value',flat=True).first()
    return parse(raw,LIMITS['maxPromptLength'])


def validate_prompt(prompt,user_id=None):
    if not prompt: raise InvalidRequest('Prompt is required.')
    maximum = prompt_limit(user_id)
    length = utf16_length(prompt)
    if length > maximum:
        raise InvalidRequest(f'Prompt is too long (max {maximum} characters, this one is {length}). An admin can raise this limit from the dashboard.')


def refuse_retired(model):
    """A retired model keeps its history but takes no new jobs; it is never silently swapped for its replacement."""
    message = retirement_message(model)
    if message: raise InvalidRequest(message)


class ModelUnavailable(InvalidRequest):
    pass


# The refusals a switched-off provider has always given (here and in the paid guard); every other model new jobs may
# not use gets the Kling wording.
UNAVAILABLE_MESSAGES = {'omnihuman': 'OmniHuman is not enabled. Choose another video model.',
                        'omni': '{name} is not enabled', 'magnific': 'Magnific upscaling is not enabled'}


def refuse_unavailable(model, kind):
    """New jobs use only models the composer offers (apps.generation.availability): unknown, unoffered and
    switched-off models are refused before anything is stored or priced, with or without the paid guard."""
    definition = model_definition(model)
    if definition is not None and available(definition):
        return
    name = definition['name'] if definition else string(model)
    provider = definition.get('provider') if definition and definition.get('offered') is True else None
    message = UNAVAILABLE_MESSAGES.get(provider, '{name} is not enabled. Choose another {kind} model.')
    raise ModelUnavailable(message.format(name=name, kind=kind))


def image_input(body, user_id):
    model = default(body.get('model'),'Nano Banana Pro')
    refuse_retired(model)
    refuse_unavailable(model, 'image')
    if (body.get('imageGenerationOptions') or body.get('imageReferenceFiles')) and not capability(model, 'generationControls', None):
        raise InvalidRequest('This model does not support advanced image generation controls.')
    resolution = body.get('resolution')
    if resolution is None: resolution = '2K' if is_provider_model(body.get('model'),'seedream') else UNDEFINED
    item = dict(kind='image',prompt=trim(body.get('prompt')),model=model,
        aspectRatio=default(body.get('aspectRatio'),'1:1'),resolution=resolution,
        projectId=default(body.get('projectId'),UNDEFINED),folderId=default(body.get('folderId'),UNDEFINED),
        seed=body['seed'] if capability(model,'seed') and integer(body.get('seed')) else UNDEFINED)
    validate_prompt(item['prompt'],user_id)
    if capability(model, 'generationControls', None):
        from apps.generation.providers.gemini_options import options_for, reference_files_for, advanced_request
        try:
            options = options_for(model, body)
            item['submissionInput'] = {'generationOptions': options}
            if capability(model, 'imageThread', False) and not any(body.get(key) for key in ('imageMask', 'imageTask', 'imageLayers')):
                # A face judge needs references and a best-of batch, which runs on generateContent only.
                face_judged = not advanced_request(options, resolution) and bool(body.get('referenceImages') or asset_slugs(item['prompt']))
                item['submissionInput']['interactionSession'] = not face_judged
            files = reference_files_for(model, body, user_id)
            if files:
                item['submissionInput']['generationReferenceFiles'] = files
        except ValueError as error:
            raise InvalidRequest(str(error)) from None
        if is_provider_model(model, 'gemini'):
            # Mask editing, SVG layering and layer decomposition ride alongside the generation controls.
            item['submissionInput'].update(validate_gemini_options(item, body) or {})
        if resolution is not None and resolution is not UNDEFINED and resolution not in capability(model, 'resolutions', []):
            raise InvalidRequest('Unsupported image resolution.')
        if item['aspectRatio'] not in capability(model, 'aspectRatios', []):
            raise InvalidRequest('Unsupported image aspect ratio.')
    elif is_provider_model(model,'openai'):
        item['submissionInput'] = validate_openai_image(item, body)
    elif is_provider_model(model,'gemini'):
        gemini_options = validate_gemini_options(item, body)
        if gemini_options:
            item['submissionInput'] = gemini_options
    elif capability(model,'backgrounds',[]):
        item['submissionInput'] = validate_seedream_background(item, body)
    return clean(item)


def validate_gemini_options(item, body):
    """Nano Banana 3 editing/layering options: hard mask edit (`imageMask`), `imageTask` (`SVG_LAYERING`), or `imageLayers`."""
    model = item['model']
    name = model_definition(model)['name']
    options = {}
    mask = body.get('imageMask')
    task = body.get('imageTask')
    layers = validate_layer_decomposition(item, body)
    if mask is not None:
        if not capability(model, 'maskEditing', False):
            raise InvalidRequest(f'{name} does not support mask editing.')
        if not isinstance(mask, dict) or not isinstance(mask.get('baseImage'), str) or not mask['baseImage'].strip() \
                or ('regions' not in mask and (not isinstance(mask.get('mask'), str) or not mask['mask'].strip())):
            raise InvalidRequest('imageMask must include non-empty baseImage and mask strings.')
        if layers is not None or task is not None:
            raise InvalidRequest('Mask editing cannot be combined with layers or another imageTask.')
        if 'regions' in mask:
            from .mask_regions import validate_regions
            try:
                options['maskEdit'] = {'baseImage': mask['baseImage'].strip(), 'regions': validate_regions(mask)}
            except ValueError as error:
                raise InvalidRequest(str(error)) from None
            controls = body.get('imageGenerationOptions') or {}
            if (body.get('imageReferenceFiles') or controls.get('youtubeUrl') or controls.get('systemInstruction')
                    or controls.get('dimensions') or controls.get('background') == 'transparent'
                    or body.get('imageBackground') == 'transparent' or controls.get('format') == 'jpeg'):
                raise InvalidRequest('Tagged mask edits require opaque PNG output without custom dimensions, system instructions, videos or documents.')
        else:
            options['maskEdit'] = {'baseImage': mask['baseImage'].strip(), 'mask': mask['mask'].strip()}
    if task is not None:
        if task == 'SVG_LAYERING':
            if not capability(model, 'svgLayering', False):
                raise InvalidRequest(f'{name} does not support SVG_LAYERING.')
        else:
            raise InvalidRequest(f'Unsupported imageTask: {string(task)}.')
        if layers is not None:
            raise InvalidRequest('imageTask cannot be combined with imageLayers.')
        options['task'] = task
    if layers is not None:
        options['layers'] = layers
    return options or None


def validate_layer_decomposition(item, body):
    """Layer decomposition (`imageLayers`) within the model's `layerDecomposition` limits: Seedream 5.5 takes one source
    image and returns a base image and up to 99 layers with optional rich-text OCR; Nano Banana 3 returns 3-6 prompt-driven
    raster layers. The provider returns transparent PNG layers itself, so a background choice is refused."""
    options = body.get('imageLayers')
    if options is None:
        return None
    name, limits = model_definition(item['model'])['name'], capability(item['model'],'layerDecomposition',None)
    if limits is None:
        raise InvalidRequest(f'{name} does not support layer decomposition.')
    if not isinstance(options, dict):
        raise InvalidRequest('imageLayers must be an object.')
    maximum = options.get('maxImages', limits['defaultImages'])
    if not integer(maximum) or not limits['minImages'] <= maximum <= limits['maxImages']:
        raise InvalidRequest(f'imageLayers.maxImages must be a whole number from {limits["minImages"]} to {limits["maxImages"]}.')
    text = options.get('textRecognition', False)
    if type(text) is not bool:
        raise InvalidRequest('imageLayers.textRecognition must be true or false.')
    if body.get('imageBackground') not in (None, 'opaque'):
        raise InvalidRequest('Layer decomposition always returns transparent layers; do not send a background.')
    return {'maxImages': int(maximum), 'textRecognition': text}


def validate_seedream_background(item, body):
    """Seedream 5.5 takes an opaque or transparent background (opaque when not sent), stored as the job's submission input."""
    name, backgrounds = model_definition(item['model'])['name'], capability(item['model'],'backgrounds',[])
    layers = validate_layer_decomposition(item, body)
    if layers is not None:
        return {'layers': layers}
    background = body.get('imageBackground', 'opaque')
    if background not in backgrounds:
        raise InvalidRequest(f'{name} background must be {" or ".join(backgrounds)} (got {string(background)}).')
    return {'background': background}


def validate_openai_image(item, body):
    """GPT Image 2.5 accepts only a size from its registry table (a ratio and tier), its qualities and backgrounds and at
    most 16 reference images per request; the quality and background (high and opaque when not sent) become the job's
    stored submission input."""
    from apps.generation.providers import openai_image
    name, resolution, ratio = model_definition(item['model'])['name'], item['resolution'], item['aspectRatio']
    sizes = capability(item['model'],'imageSizes',{})
    if not isinstance(ratio, str) or ratio not in sizes:
        raise InvalidRequest(f'{name} does not support {string(ratio)}. Supported: {", ".join(sizes)}')
    if resolution is not UNDEFINED and (not isinstance(resolution, str) or resolution not in sizes[ratio]):
        raise InvalidRequest(f'{name} supports {"/".join(sizes[ratio])} at {ratio} only (got {string(resolution)}).')
    references = body.get('referenceImages')
    count = len(references) if isinstance(references, list) else 0
    if count > openai_image.MAX_IMAGES:
        raise InvalidRequest(f'{name} accepts at most {openai_image.MAX_IMAGES} reference images per request (got {count}).')
    quality, background = body.get('imageQuality', openai_image.DEFAULT_QUALITY), body.get('imageBackground', openai_image.DEFAULT_BACKGROUND)
    qualities, backgrounds = capability(item['model'],'qualities',[]), capability(item['model'],'backgrounds',[])
    if quality not in qualities:
        raise InvalidRequest(f'{name} quality must be one of {", ".join(qualities)} (got {string(quality)}).')
    if background not in backgrounds:
        raise InvalidRequest(f'{name} background must be {" or ".join(backgrounds)} (got {string(background)}).')
    return {'quality': quality, 'background': background}


def video_input(body, user_id=None):
    model = default(body.get('model'),'Higgsfield Seedance 2.0')
    refuse_retired(model)
    refuse_unavailable(model, 'video')
    prompt, ratio, resolution = trim(body.get('prompt')), default(body.get('aspectRatio'),'16:9'), default(body.get('resolution'),'1080p')
    if 'bitrateMode' in body and body['bitrateMode'] not in ('standard','high'):
        raise InvalidRequest('Bitrate must be either standard or high.')
    controls = {}
    if capability(model,'draft'): controls['draftMode'] = body.get('draftMode') is True
    if capability(model,'bitrate'): controls['bitrateMode'] = body.get('bitrateMode','high')
    if controls.get('draftMode') and resolution != '480p': raise InvalidRequest('Seedance 2.5 draft generations must use 480p resolution.')
    max_videos = capability(model,'maxReferenceVideos',None)
    if max_videos is None: max_videos = 10
    def references(name, enabled, maximum):
        source = body.get(name)
        return [value for value in source if isinstance(value,str) and value][:maximum] if enabled and isinstance(source,list) else []
    videos = references('referenceVideos',capability(model,'videoReference'),max_videos)
    max_audios = capability(model, 'maxReferenceAudios', 10 if capability(model,'editExtend') else 3)
    if capability(model,'audio') and isinstance(body.get('referenceAudios'),list) and len(body['referenceAudios']) > max_audios:
        raise InvalidRequest(f'{string(model)} accepts at most {max_audios} reference audio clips (got {len(body["referenceAudios"])}).')
    audios = references('referenceAudios',capability(model,'audio'),max_audios)
    mode = body.get('videoTaskMode') if body.get('videoTaskMode') in ('generate','edit','extend') else 'generate'
    duration = default(body.get('duration'),UNDEFINED if mode == 'edit' else 5)
    frames = capability(model,'firstLastFrame') or capability(model,'firstFrameContinuation')
    first = body.get('firstFrame') if isinstance(body.get('firstFrame'),str) else body.get('continuationFrame')
    first = first if frames and isinstance(first,str) else UNDEFINED
    last = body.get('lastFrame') if frames and isinstance(body.get('lastFrame'),str) else UNDEFINED
    if model_definition(model).get('id') == 'seedance-25' and resolution == '4k':
        if body.get('videoTaskMode', 'generate') not in ('generate', 'edit', 'extend'):
            raise InvalidRequest('Unsupported Seedance 2.5 video task mode.')
        if ratio not in capability(model, 'aspectRatios', []) and ratio != 'adaptive':
            raise InvalidRequest('Seedance 2.5 4K does not support this aspect ratio.')
        if (mode != 'generate' or truthy(first)) and body.get('aspectRatio') not in (None, 'adaptive'):
            raise InvalidRequest('Seedance 2.5 4K Edit, Extend and frame tasks require adaptive aspect ratio.')
        if mode != 'generate' or truthy(first):
            ratio = 'adaptive'
        if mode == 'edit' and body.get('duration') not in (None, -1):
            raise InvalidRequest('Seedance 2.5 Edit requires automatic duration (-1).')
    if mode != 'generate' and (truthy(first) or truthy(last)): raise InvalidRequest('Frame generation cannot be combined with Edit/Extend.')
    if truthy(last) and not truthy(first): raise InvalidRequest('A first frame is required when providing a last frame.')
    if not prompt and not is_provider_model(model, 'omnihuman'): raise InvalidRequest('Prompt is required.')
    max_images = capability(model,'maxReferenceImages',None)
    images = body.get('referenceImages')
    if max_images is not None and isinstance(images,list) and len(images)>max_images:
        raise InvalidRequest(f'{string(model)} accepts at most {max_images} reference images (got {len(images)}).')
    if prompt: validate_prompt(prompt,user_id)
    if is_provider_model(model, 'omnihuman'):
        if body.get('referenceVideos') or any(body.get(key) for key in ('firstFrame', 'lastFrame', 'continuationFrame')) or mode != 'generate' or body.get('draftMode') or body.get('draftTaskId'):
            raise InvalidRequest('OmniHuman accepts an image and audio only; video references, frames, Draft, Edit and Extend are unavailable.')
        model, ratio, resolution = model_definition(model)['name'], 'Auto', 'Auto'
    if isinstance(body.get('referenceVideos'),list) and len(body['referenceVideos'])>max_videos and capability(model,'videoReference'):
        raise InvalidRequest(f'{string(model)} accepts at most {max_videos} reference clips (got {len(body["referenceVideos"])}).')
    resolutions = capability(model,'resolutions',['480p','720p','1080p'])
    if resolutions and resolution not in resolutions:
        raise InvalidRequest(f'{string(model)} supports {"/".join(resolutions)} only (got {string(resolution)}).')
    bounds = capability(model,'durationRange',None)
    if mode != 'edit' and bounds and duration is not None and (not integer(duration) or not bounds['min']<=duration<=bounds['max']):
        raise InvalidRequest(f'{string(model)} supports {bounds["min"]}-{bounds["max"]}s durations (got {string(duration)}).')
    if mode != 'generate':
        if not capability(model,'editExtend'): raise InvalidRequest(f'{string(model)} does not support {"Edit" if mode == "edit" else "Extend"}.')
        if not videos: raise InvalidRequest(f'Attach a reference clip to {"edit" if mode == "edit" else "extend"} a video.')
    if is_provider_model(model,'omni'):
        if ratio not in capability(model,'aspectRatios',[]): raise InvalidRequest(f'{string(model)} supports 16:9/9:16 aspect ratios only (got {string(ratio)}).')
        durations = capability(model,'durations',[])
        if not integer(duration) or duration not in durations:
            raise InvalidRequest(f'{string(model)} supports {"/".join(map(str,durations))}s durations (got {string(duration)}).')
    return clean(dict(kind='video',prompt=prompt,model=model,aspectRatio=ratio,resolution=resolution,duration=duration,
        generateAudio=is_provider_model(model, 'omnihuman') or body.get('generateAudio') is True and bool(capability(model,'audio')),
        referenceVideos=videos if videos else UNDEFINED,referenceAudios=audios if audios else UNDEFINED,
        firstFrame=first,lastFrame=last,**controls,videoTaskMode=mode if mode != 'generate' else UNDEFINED,
        projectId=default(body.get('projectId'),UNDEFINED),folderId=default(body.get('folderId'),UNDEFINED),
        seed=body['seed'] if capability(model,'seed') and integer(body.get('seed')) else UNDEFINED,
        sourceGenerationId=None,draftTaskId=None))


def has_length(value):
    return bool(value) if isinstance(value,(str,list)) else bool(value.get('length')) if isinstance(value,dict) else False


def assets(user_id):
    """The asset pool @tags resolve against for ``user_id``: none from a project that user may not see."""
    return [asset_json(row) for row in visibility.visible_to(user_id, Asset.objects.all())]


def prepare_image(item, body, identifier, user_id):
    references = body.get('referenceImages')
    reference_count = None
    if is_provider_model(item['model'],'seedream'):
        try:
            seedream_size(item.get('resolution','2K'),item['aspectRatio'],item['model'])
            resolved = resolve_seedream_references(item['prompt'],assets(user_id),references if references is not None else [],item['model'])
            if resolved['references']:
                require_native_image_runtime()
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
        # Storage failures are internal errors, not public input validation.
        references = save_reference_images(references if references is not None else [],identifier)
        try:
            resolved = resolve_seedream_references(item['prompt'],assets(user_id),references,item['model'])
            reference_count = len(resolved['references'])
            require_single_layer_source(item, reference_count)
            prepare_seedream_references(resolved['references'],identifier,user_id=user_id,sign=False,persist=False)
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
    prepared = {'costCents':image_cost(item,references,reference_count)}
    if has_length(references): prepared['referenceImages'] = save_reference_images(references,identifier)
    submission_input = item.get('submissionInput')
    if isinstance(submission_input, dict) and isinstance(submission_input.get('maskEdit'), dict):
        mask_edit = submission_input['maskEdit']
        if mask_edit.get('regions'):
            from .mask_regions import validate_images
            try:
                validate_images(mask_edit, get_storage())
            except (ValueError, OSError) as error:
                raise InvalidRequest(str(error)) from None
            saved = save_reference_images([mask_edit['baseImage'], *[r['mask'] for r in mask_edit['regions']]], f'{identifier}-mask')
            stored = {'baseImage': saved[0], 'regions': [{**r, 'mask': saved[i + 1]} for i, r in enumerate(mask_edit['regions'])]}
        else:
            saved = save_reference_images([mask_edit['baseImage'], mask_edit['mask']], f'{identifier}-mask')
            stored = {'baseImage': saved[0], 'mask': saved[1]}
        prepared['submissionInput'] = {**submission_input, 'maskEdit': stored}
    return prepared


def require_single_layer_source(item, reference_count):
    if (item.get('submissionInput') or {}).get('layers') and reference_count != 1:
        raise ValueError('Layer decomposition takes exactly one source image; this prompt resolves to %d.' % reference_count)


def image_cost(item, references, reference_count=None):
    cost_input = {**item,'hasReferenceImage':has_length(references)}
    if reference_count is not None: cost_input['referenceCount'] = reference_count
    return compute_cost(cost_input,read_pricing())


def quote_image(item, body, user_id):
    """The estimate prepare_image records, without storing references; their bytes are checked at submission."""
    references = body.get('referenceImages')
    reference_count = None
    if is_provider_model(item['model'],'seedream'):
        try:
            seedream_size(item.get('resolution','2K'),item['aspectRatio'],item['model'])
            reference_count = len(resolve_seedream_references(item['prompt'],assets(user_id),references if references is not None else [],item['model'])['references'])
            require_single_layer_source(item, reference_count)
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
    return image_cost(item,references,reference_count) * len(((item.get('submissionInput') or {}).get('maskEdit') or {}).get('regions') or [None])


def registered_portrait_ids(item, body):
    """Registered BytePlus portrait identities referenced by a video request."""
    values = list(body.get('referenceImages') or [])
    values.extend(item.get(key) for key in ('firstFrame', 'lastFrame', 'continuationFrame'))
    result = []
    for value in values:
        if not isinstance(value, str):
            continue
        identifier = None
        if value.startswith('asset://'):
            identifier = value[len('asset://'):]
        elif '#bp_asset_id=' in value:
            fragment = value.split('#', 1)[1]
            identifier = unquote(fragment[len('bp_asset_id='):]) if fragment.startswith('bp_asset_id=') else None
        if identifier is None:
            continue
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', identifier):
            raise ValueError('Invalid registered portrait identity.')
        if identifier not in result:
            result.append(identifier)
    if len(result) > 50:
        raise ValueError('Too many registered portrait references.')
    return result


def verify_registered_portraits(item, body, client_factory=None):
    """Stop before queueing (and billing) when a registered portrait is gone at BytePlus."""
    try:
        refs = registered_portrait_ids(item, body)
        if refs:
            if client_factory is None:
                from apps.assets.byteplus_readonly import get_asset_client as client_factory
            client = client_factory()
            for ref in refs:
                remote = client.get_asset(ref, project_name='default')
                if (not isinstance(remote, dict) or remote.get('Id') != ref or str(remote.get('Status', '')).lower() != 'active'
                        or remote.get('ProjectName', 'default') != 'default'):
                    raise ValueError('inactive')
    except Exception:
        raise InvalidRequest('Portrait unavailable or remote registration could not be verified. No generation was queued.') from None


def verify_no_retired_portrait_links(item, body):
    """Automatic portraits: a bare asset:// link names a BytePlus asset of the old Gallery, deleted by portraits_cutover.
    Refused here with the reference named; an image carrying only a #bp_asset_id marker is fine, the worker pools its bytes."""
    labelled = [(f'@img{index}', value, index) for index, value in enumerate(body.get('referenceImages') or [], start=1)]
    labelled += [(label, item.get(key), None) for key, label in (('firstFrame', 'The first frame'), ('lastFrame', 'The last frame'),
                                                                 ('continuationFrame', 'The continuation frame'))]
    for label, value, index in labelled:
        if isinstance(value, str) and value.startswith('asset://'):
            raise PortraitUnavailable(f'{label} is an old portrait link that no longer exists. Add the image again; nothing was queued.', index)


class PortraitUnavailable(InvalidRequest):
    def __init__(self, message, reference_index=None):
        super().__init__(message)
        self.reference_index = reference_index


def portrait_reference_problem(portrait):
    """Why a Gallery portrait cannot be sent to Seedance, or None when it can."""
    if portrait is None:
        return None
    status = str(portrait.get('status') or '').lower()
    if portrait.get('byteplusAssetId') and status == 'active':
        return None
    if status in ('previewdeleted', 'deleted'):
        return 'was removed from the Portrait Gallery'
    if status in ('failed', 'error', 'rejected'):
        return 'could not be prepared for video'
    return 'is not ready for video yet'


def verify_portrait_references(item, body, lookup=None):
    """Refuse at submit time what the worker would refuse later (deleted or unready portraits).

    Plain portrait URLs are looked up locally; nothing is sent to a provider.
    Applies to the native Seedance path, the one that resolves Gallery portraits.
    """
    model = item.get('model') or ''
    if is_provider_model(model, 'omni') or is_provider_model(model, 'higgsfield'):
        return
    if lookup is None:
        from apps.assets.portrait_db import get_portrait_asset_by_image_url as lookup
    labelled = [(f'Reference {index}', value, index) for index, value in enumerate(body.get('referenceImages') or [], start=1)]
    labelled += [(label, item.get(key), None) for key, label in (('firstFrame', 'The first frame'), ('lastFrame', 'The last frame'),
                                                                 ('continuationFrame', 'The continuation frame'))]
    for label, value, index in labelled:
        if not isinstance(value, str) or not value or value.startswith(('asset://', 'data:')) or re.search(r'[?&#]bp[-_]asset', value):
            continue
        try:
            portrait = lookup(value)
            problem = portrait_reference_problem(portrait)
        except Exception:
            raise InvalidRequest('Portraits could not be checked right now. Try again; nothing was queued.') from None
        if problem:
            name = portrait.get('name')
            named = f'{label} ("{str(name)[:80]}")' if name else label
            raise PortraitUnavailable(f'{named} {problem}. Remove it from the references and try again; nothing was queued.', index)


class ReferenceAudioRejected(InvalidRequest):
    def __init__(self, message, audio_index=None):
        super().__init__(message)
        self.audio_index = audio_index


# BytePlus enforces a 30 s clip limit as "<= 30.2"; match what it really accepts.
AUDIO_LIMIT_SLACK_SECONDS = 0.2
# Measuring runs inside the enqueue request (gunicorn times out at 25 s), and a model may take
# up to 10 clips. Past this budget the remaining clips are left to the provider.
AUDIO_CHECK_BUDGET_SECONDS = 8.0


def verify_reference_audio_durations(item, measure=None, *, budget_seconds=AUDIO_CHECK_BUDGET_SECONDS, clock=time.monotonic):
    """Refuse audio the provider would reject on length, before anything is queued.

    A clip that cannot be read or measured, or is reached after the time
    budget, is let through: the provider stays the authority, and a measuring
    problem here must never block an artist or time out the request.
    Only the clips the worker sends are checked: the @audioN tags the prompt
    names, or every clip when it names none (resolve_references).
    """
    limits = capability(item.get('model'), 'referenceAudioSeconds', None)
    refs = item.get('referenceAudios') or []
    if not limits or not refs:
        return
    measure = measure or measure_reference_audio
    rule = (f'{string(item.get("model"))} accepts reference audio clips of '
            f'{limits["clipMin"]}-{limits["clipMax"]}s each and {limits["totalMax"]}s in total')
    sent = [n for n in mention_indices(item.get('prompt'), 'audio') if n <= len(refs)] or range(1, len(refs) + 1)
    total, complete = 0.0, True
    deadline = clock() + budget_seconds
    for index in sent:
        if clock() >= deadline:
            logger.warning('reference_audio_check_budget_exhausted unchecked_from=%s', index)
            complete = False
            break
        seconds = measure(refs[index - 1])
        if seconds is None:
            complete = False
            continue
        if seconds > limits['clipMax'] + AUDIO_LIMIT_SLACK_SECONDS:
            raise ReferenceAudioRejected(f'@audio{index} is {seconds:.1f}s long. {rule}. Trim it and try again; nothing was queued.', index)
        if seconds < limits['clipMin'] - AUDIO_LIMIT_SLACK_SECONDS:
            raise ReferenceAudioRejected(f'@audio{index} is only {seconds:.1f}s long. {rule}. Use a longer clip and try again; nothing was queued.', index)
        total += seconds
    if complete and total > limits['totalMax'] + AUDIO_LIMIT_SLACK_SECONDS:
        raise ReferenceAudioRejected(f'The reference audio adds up to {total:.1f}s. {rule}. Shorten or remove a clip and try again; nothing was queued.')


def measure_reference_audio(ref):
    try:
        data = get_storage().read_reference_bytes(ref, max_bytes=MAX_AUDIO_BYTES)['bytes']
    except Exception as error:
        logger.warning('reference_audio_read_failed reason=%s', type(error).__name__)
        return None
    return audio_seconds(data)


class ReferenceVideoRejected(InvalidRequest):
    pass


# BytePlus enforces Seedance 2.5's 30 s reference-video total as "<= 30.2", like its audio limit.
VIDEO_LIMIT_SLACK_SECONDS = 0.2
# Probing runs inside the enqueue request too, after the audio check; past this budget the remaining clips are left to the provider.
VIDEO_CHECK_BUDGET_SECONDS = 6.0
VIDEO_PROBE_SECONDS = 5.0


def verify_reference_video_durations(item, measure=None, *, budget_seconds=VIDEO_CHECK_BUDGET_SECONDS, clock=time.monotonic):
    """Refuse reference clips the provider would reject on their total length, before anything is queued.

    Only the clips the worker sends are summed: the @vidN tags the prompt names, or every clip when it
    names none (resolve_references). A clip that cannot be measured, or is reached after the time budget,
    counts as unknown: the request is refused only when the clips measured already pass the limit.
    """
    limits = capability(item.get('model'), 'referenceVideoSeconds', None)
    refs = item.get('referenceVideos') or []
    if not limits or not refs:
        return
    measure = measure or measure_reference_video
    sent = [n for n in mention_indices(item.get('prompt'), 'vid') if n <= len(refs)] or range(1, len(refs) + 1)
    total, unknown = 0.0, False
    deadline = clock() + budget_seconds
    for index in sent:
        remaining = deadline - clock()
        if remaining <= 0:
            logger.warning('reference_video_check_budget_exhausted unchecked_from=%s', index)
            break
        seconds = measure(refs[index - 1], timeout=min(VIDEO_PROBE_SECONDS, remaining))
        unknown = unknown or seconds is None
        total += seconds or 0
        if total > limits['totalMax'] + VIDEO_LIMIT_SLACK_SECONDS:
            raise ReferenceVideoRejected(
                f'The reference videos add up to {total:.1f}s{" or more" if unknown or index != sent[-1] else ""}. '
                f'{string(item.get("model"))} accepts at most {limits["totalMax"]}s of reference video in total. '
                'Trim or remove a clip and try again; nothing was queued.')


def measure_reference_video(ref, *, timeout=VIDEO_PROBE_SECONDS):
    """Seconds of a stored reference clip, read with ffprobe in place, or None when it cannot be measured."""
    key = media_key_from_ref(ref, getattr(settings, 'GCP_MEDIA_CDN_URL', ''))
    if not key or is_export_key(key):
        return None
    try:
        info = video_limits.probe_stored(get_storage(), key, timeout=timeout)
    except Exception as error:
        logger.warning('reference_video_probe_failed reason=%s', type(error).__name__)
        return None
    seconds = info and info['seconds']
    return seconds if seconds and math.isfinite(seconds) and seconds > 0 else None


class FramesWithReferencesRejected(InvalidRequest):
    pass


def verify_frames_without_references(item, body, user_id):
    """Refuse a first/last-frame video that also carries reference media, before anything is priced or queued.

    BytePlus Seedance runs first/last-frame generation and omni reference (reference images, videos and audio) as
    separate task types and rejects a request that mixes them with 400 InvalidParameter. The references counted are
    the ones the worker would send: attached images or @asset tags (combined_references), and the @vid/@audio clips
    resolve_references keeps. Nothing is dropped: the artist removes the frames or the references.
    """
    model = item.get('model') or ''
    if not (truthy(item.get('firstFrame')) or truthy(item.get('lastFrame'))) or not is_provider_model(model, 'byteplus'):
        return
    from .video_execution import combined_references, read_assets
    prompt = item.get('prompt')
    images = len(combined_references(prompt, read_assets(item.get('projectId'), user_id), list(body.get('referenceImages') or [])))
    videos = len(resolve_references(prompt, item.get('referenceVideos') or [], 'vid'))
    audios = len(resolve_references(prompt, item.get('referenceAudios') or [], 'audio'))
    attached = [f'{count} reference {noun}{"s" if count != 1 else ""}' for count, noun in ((images, 'image'), (videos, 'video'), (audios, 'audio clip')) if count]
    if attached:
        listed = attached[0] if len(attached) == 1 else ', '.join(attached[:-1]) + ' and ' + attached[-1]
        raise FramesWithReferencesRejected(
            f'{string(model)} cannot use a first or last frame together with reference images, videos or audio '
            f'(this request has {listed}). Remove the frames or the references and try again; nothing was queued.')


class ReferenceImageRejected(InvalidRequest):
    def __init__(self, message, reference_index=None):
        super().__init__(message)
        self.reference_index = reference_index


# Reading headers happens inside the enqueue request too; references reached after this budget are left to the worker's check.
IMAGE_CHECK_BUDGET_SECONDS = 8.0


def verify_reference_image_sizes(item, body, user_id, measure=None, *, budget_seconds=IMAGE_CHECK_BUDGET_SECONDS, clock=time.monotonic):
    """Refuse Seedance image references the provider would reject on size, before anything is queued.

    BytePlus needs a short side of at least 300 px and a ratio of 0.4-2.5. Larger images are not an error:
    inline references are downscaled to 2048 px and pool assets are resized into the 6000 px / 30 MB bounds.
    An image that cannot be read, or is reached after the time budget, is let through; the worker repeats
    this check before any paid submission.
    """
    if not is_provider_model(item.get('model') or '', 'byteplus'):
        return
    from .video_execution import combined_references, read_assets
    uploads = list(body.get('referenceImages') or [])
    labelled = [(ref['tag'], ref['imageUrl'], int(tag[4:]) if (tag := ref['tag']).startswith('@img') and tag[4:].isdigit() else None) for ref in combined_references(item.get('prompt'), read_assets(item.get('projectId'), user_id), uploads)]
    labelled += [(label, item.get(key), None) for key, label in (('firstFrame', 'The first frame'), ('lastFrame', 'The last frame'))]
    measure = measure or image_limits.reference_dimensions
    deadline = clock() + budget_seconds
    for label, ref, index in labelled:
        if not isinstance(ref, str) or not ref:
            continue
        if clock() >= deadline:
            logger.warning('reference_image_check_budget_exhausted unchecked_from=%s', label)
            break
        size = measure(ref)
        if size and image_limits.seedance_problem(*size):
            raise ReferenceImageRejected(image_limits.seedance_message(label, *size, image_limits.SIZE_TAIL), index)


def omnihuman_cost(item, body, user_id):
    """Check OmniHuman's one image and one audio, set the duration from the audio, and price it."""
    from .omnihuman_inputs import validate
    from .video_execution import combined_references, read_assets
    from apps.generation.references import resolve_references
    combined = combined_references(item['prompt'], read_assets(item.get('projectId'), user_id), body.get('referenceImages') or [])
    audios = resolve_references(item['prompt'], item.get('referenceAudios') or [], 'audio')
    try:
        seconds = validate([ref['imageUrl'] for ref in combined], audios)
    except ValueError as error:
        raise InvalidRequest(str(error)) from None
    item['duration'] = math.ceil(seconds)
    try:
        return compute_cost(item, read_pricing())
    except ValueError as error:
        raise InvalidRequest(str(error)) from None


def quote_video(item, body, user_id):
    """The estimate prepare_video records, without its reference byte checks or storing references."""
    if is_provider_model(item.get('model'), 'omnihuman'):
        return omnihuman_cost(item, body, user_id)
    verify_frames_without_references(item, body, user_id)
    return compute_cost(item, read_pricing())


def prepare_video(item, body, identifier, user_id):
    if is_provider_model(item.get('model'), 'omnihuman'):
        cost = omnihuman_cost(item, body, user_id)
        refs = save_reference_images(body.get('referenceImages') or [], identifier)
        return {'referenceImages': refs, 'costCents': cost}
    verify_frames_without_references(item, body, user_id)
    verify_reference_audio_durations(item)
    verify_reference_video_durations(item)
    managed = getattr(settings, 'VEEVEE_MANAGED_PORTRAITS', False)
    model = item.get('model') or ''
    pooled = managed and not is_provider_model(model, 'omni') and not is_provider_model(model, 'higgsfield')
    if pooled:      # the automatic pool makes every face a portrait at run time; old #bp_asset_id markers are ignored, not checked remotely
        verify_no_retired_portrait_links(item, body)
    elif not managed:
        verify_portrait_references(item, body)
    verify_reference_image_sizes(item, body, user_id)
    if not pooled:
        verify_registered_portraits(item, body)
    result = {'costCents':compute_cost(item,read_pricing())}
    if has_length(body.get('referenceImages')): result['referenceImages'] = save_reference_images(body['referenceImages'],identifier)
    for field,suffix,output in [('firstFrame','firstframe','continuationFrameUrl'),('lastFrame','lastframe','lastFrameUrl')]:
        value = item.pop(field,None)
        if truthy(value): result[output] = save_reference_images([value],f'{identifier}-{suffix}')[0]
    return result


def persist(item):
    if not paid_guard.enabled():
        return _persist(item)
    return paid_guard.persist(_persist, item)


@transaction.atomic
def _persist(item):
    fields = {camel(field.attname):field.attname for field in Generation._meta.concrete_fields}
    values = {fields[key]:value for key,value in item.items() if key in fields}
    row = Generation.objects.create(**values)
    if row.kind != 'text':     # a text job (board AI) is not library media and takes no library name
        assign_generation_naming(row.id,row.folder_id,row.project_id,item['createdAt'])
    row.refresh_from_db()
    return row


def finish_enqueue(item, prepared, identifier, now, user_id):
    result = {**item,**prepared,'id':str(identifier),'status':'queued','createdAt':now,'updatedAt':now}
    if 'interactionSession' in (result.get('submissionInput') or {}):
        result.setdefault('imageThreadId', str(identifier))
    if user_id is not None: result['userId'] = str(user_id)
    warnings = reference_warnings(item['prompt'], result.get('referenceImages'), assets(user_id))
    row = persist(result)
    from apps.generation.serialization import generation_item
    public = generation_item(row)
    result.update(filename=public['filename'], priceCents=public['priceCents'])
    result.update({key: public[key] for key in ('imageQuality', 'imageBackground', 'imageGenerationOptions', 'imageReferenceFiles') if key in public})
    log_activity(user_id,'generate',{'id':str(identifier),'kind':item['kind'],'model':item['model'],'costCents':prepared['costCents']})
    if warnings:
        result['referenceWarnings'] = warnings
    return result


def validate_draft(source, now=None):
    now = now_ms() if now is None else now
    if source is None: return 'Source generation not found.'
    if source.kind != 'video': return 'Only video drafts can be finalized.'
    if source.model != 'Seedance 2.5': return 'Only Seedance 2.5 drafts can be finalized.'
    if source.draft_mode is not True: return 'This generation is not a draft.'
    if source.status != 'succeeded': return 'The draft must finish successfully before it can be finalized.'
    if not source.task_id: return 'The draft has no provider task ID and cannot be finalized.'
    if now-source.created_at>7*24*60*60*1000: return 'This draft is older than seven days and can no longer be finalized.'
    return None


def build_final(source,user_id,now=None,*,resolution='1080p'):
    if resolution not in ('1080p', '4k'):
        raise InvalidRequest('Seedance 2.5 final resolution must be 1080p or 4k.')
    now = now_ms() if now is None else now
    item = dict(id=str(uuid.uuid4()),kind='video',status='queued',prompt=source.prompt,model=source.model,
        aspectRatio=source.aspect_ratio,resolution=resolution,userId=str(user_id),costBasis='estimated',
        draftMode=False,sourceGenerationId=str(source.id),draftTaskId=source.task_id,createdAt=now,updatedAt=now)
    for field in ('duration','reference_images','reference_videos','reference_audios','project_id','folder_id','generate_audio','bitrate_mode','video_task_mode'):
        value = getattr(source,field)
        if value is not None: item[camel(field)] = str(value) if isinstance(value,uuid.UUID) else value
    item['costCents'] = compute_cost(item,read_pricing())
    return item
