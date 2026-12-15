"""Provider image execution; the caller owns task receipts and fenced DB writes."""
import base64
import json
import logging
import math
import os
import random
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from apps.common.leases import now_ms
from apps.generation import cost_basis, provider_cost
from apps.generation.model_registry import model_definition, capability
from apps.generation.prompting.assembler import assemble_prompt
from apps.generation.prompting import image_prep, face_judge
from apps.generation.providers import gemini, kling, openai_image, seedream, higgsfield, nb3_interactions
from apps.generation.providers.gemini_options import REFERENCE_FILE_BYTES, advanced_request
from apps.media.persistence import measure_generated_media
from apps.integrations.remote import IMAGE_RESULT_MAX_BYTES, get_media_fetcher
from apps.media.storage import get_storage
from .pricing import read_pricing, compute_cost, job_time, kling_units_to_cents, openai_token_cost
from .seedream_references import prepare_seedream_references


# One execution waits this long on an accepted asynchronous task, then frees its worker slot (the executor
# defers the row and the coordinator polls it again). The executor abandons the row at the limits below.
TASK_WAIT_MS = 10 * 60 * 1000
TASK_GIVE_UP_MS = 2 * 60 * 60 * 1000
TASK_MAX_DEFERRALS = 12
# One line per finished Gemini image job, so production shows what each response delivered (see LOGGING).
gemini_logger = logging.getLogger('veevee.generation.gemini')
TASK_ABANDONED = ('The provider did not finish this image within 2 hours, so it was stopped. It may still finish '
                  'there; nothing was resubmitted.')


def seedream_billing(item, usage):
    """The cost fields of a Seedream job that failed after ModelArk answered: billed_failed at the reported usage; free
    when nothing was generated and the inputs cost nothing; otherwise unconfirmed (with the inputs' cost when known)."""
    cost = provider_cost.seedream_usage_cost(item.model, usage, at=job_time(item))
    if cost is None:
        return {'cost_basis': cost_basis.BILLING_UNCONFIRMED, 'provider_usage': usage}
    if usage['generatedImages'] == 0:
        if cost == 0:
            return {'cost_cents': 0, 'cost_basis': cost_basis.NOT_BILLED, 'provider_usage': usage}
        return {'cost_cents': cost, 'cost_basis': cost_basis.BILLING_UNCONFIRMED, 'provider_usage': usage}
    return {'cost_cents': cost, 'cost_basis': cost_basis.BILLED_FAILED, 'provider_usage': usage}


def task_pending():
    from apps.integrations.transport import ProviderError
    return ProviderError('The provider has not finished this image yet.', code='task_pending')


def read_assets(project_id=None, user_id=None):
    from apps.assets.models import Asset
    from apps.assets.provider_projection import provider_asset_projection
    from apps.projects import visibility
    query = visibility.visible_to(user_id, Asset.objects.all())
    if project_id:
        query = query.filter(project_id=project_id)
    return [provider_asset_projection(asset) for asset in query.order_by('-created_at')]


class Dependencies:
    """Override methods or supply materialized assets/pricing before timed work."""
    def __init__(self, signal=None):
        self.signal = signal

    assets = None
    pricing = None
    read_assets = staticmethod(read_assets)
    read_pricing = staticmethod(read_pricing)
    storage = staticmethod(get_storage)
    def fetcher(self, url):
        return get_media_fetcher(signal=self.signal, max_bytes=IMAGE_RESULT_MAX_BYTES)(url)
    now = staticmethod(now_ms)
    monotonic = staticmethod(time.monotonic)
    random_seed = staticmethod(lambda: random.randrange(2147483647))
    assemble = staticmethod(assemble_prompt)
    prepare = staticmethod(image_prep.prep_reference)
    crispen = staticmethod(image_prep.crispen)
    seedream_resolve = staticmethod(seedream.resolve_seedream_references)
    seedream_prepare = staticmethod(prepare_seedream_references)
    seedream_generate = staticmethod(seedream.generate_image)
    gemini_generate = staticmethod(gemini.generate_image)
    interaction_create = staticmethod(nb3_interactions.create)
    interaction_retrieve = staticmethod(nb3_interactions.retrieve)
    kling_build = staticmethod(kling.build_input)
    kling_prepare = staticmethod(kling.prep_reference)
    kling_submit = staticmethod(kling.submit_image)
    kling_resolve = staticmethod(kling.resolve_image)
    openai_generate = staticmethod(openai_image.generate_image)
    higgsfield_upload = staticmethod(higgsfield.mcp_upload_image)
    higgsfield_submit = staticmethod(higgsfield.mcp_generate_image)
    higgsfield_await = staticmethod(higgsfield.mcp_await_job)
    judge_identity = staticmethod(face_judge.judge_identity)
    judge_candidate = staticmethod(face_judge.judge_candidate)
    temporary_directory = staticmethod(tempfile.TemporaryDirectory)

    def mock_placeholder(self, identifier, prompt, aspect_ratio, model):
        from .mock import mock_placeholder
        return mock_placeholder(identifier, prompt, aspect_ratio, model)


def task_ended(result, fallback, provider, task_id):
    """An accepted task the provider ended without a usable image. A definitive end (failed, or done with no image)
    fails the job; only our own wait running out (Higgsfield's await timeout) leaves it to be polled again."""
    from apps.generation import provider_errors
    from apps.integrations.transport import ProviderError
    message = result.get('error') or fallback
    record = result.get('providerError') or provider_errors.capture(provider, phase='task', message=message, task_id=task_id)
    if record.get('source') == 'veevee':
        return task_pending()
    error = ProviderError(message, code='task_failed', provider_response=record)
    error.terminal = True
    return error


def store_layers(deps, identifier, layers, signal):
    """Upload each decomposition layer as its own immutable PNG next to the base image; the stored record keeps what
    the provider reported (position, z-order and any rich-text OCR) so a design tool can rebuild the composition."""
    stored = []
    for layer in layers:
        signal.check()
        url = deps.storage().upload_buffer(layer['content'], f'generations/{identifier}/layers/{uuid4().hex}.png', 'png')
        signal.check()
        record = {'url': url, 'zIndex': layer.get('zIndex')}
        width, _, height = str(layer.get('size') or '').partition('x')
        if width.isdigit() and height.isdigit():
            record.update(width=int(width), height=int(height))
        for key in ('boundingBox', 'textRecognition'):
            if layer.get(key) is not None:
                record[key] = layer[key]
        stored.append(record)
    return stored


def bounded_best_of(configured, image_size):
    try:
        requested = float(configured or 2)
        if math.isnan(requested) or requested == 0:
            requested = 2
    except (ValueError, TypeError):
        requested = 2
    return math.ceil(min(max(requested, 1), 4, {'1K': 4, '2K': 3, '4K': 2}.get(image_size, 2)))


def execute_image(item, *, signal, dependencies=None, env=None, on_task=None):
    """Return snakecase success fields without mutating a generation row.

    on_task(task_id) must durably record an accepted external task before it
    returns. A stored task_id resumes polling and never submits a duplicate.
    """
    deps, env = dependencies or Dependencies(signal), os.environ if env is None else env
    signal.check()
    identifier, model = str(item.id), item.model
    prompt, ratio, resolution = item.prompt, item.aspect_ratio, item.resolution
    references = item.reference_images or []
    definition = model_definition(model) or {}
    provider = definition.get('provider')
    seed = item.seed
    if seed is None and capability(model, 'seed') and not getattr(item, 'draft_task_id', None):
        seed = deps.random_seed()
    layers = usage = None
    cost, basis, judge_score = item.cost_cents or 0, 'reconciled' if item.cost_basis == 'reconciled' else 'estimated', None
    metadata = {'kind': 'image', 'model': model, 'requestedAspectRatio': ratio,
                'supportedRatios': capability(model, 'aspectRatios', None)}

    def save(data, ext):
        signal.check()
        # A stale worker may finish uploading after another worker wins the DB
        # fence. Distinct immutable objects keep its bytes off the winner's URL.
        url = deps.storage().upload_buffer(data, f'generations/{identifier}/{uuid4().hex}.{ext}', ext)
        signal.check()
        return {'url': url, **measure_generated_media(data, ext, metadata)}

    def fetch(url):
        signal.check()
        result = deps.fetcher(url)
        signal.check()
        return result[0] if isinstance(result, tuple) else result

    def assets():
        return deps.assets if deps.assets is not None else deps.read_assets(item.project_id, item.user_id)

    def assemble(with_ratio=True):
        options = {'aspectRatio': ratio} if with_ratio else {}
        if getattr(item, 'created_via', None) == 'board':
            options['referenceUse'] = 'board'
        result = deps.assemble(prompt, assets(), references, options,
            read_image=deps.storage().read_as_base64, prep_reference=deps.prepare,
            analyze_identity=lambda mime, data, limit=3: image_prep.analyze_identity_reference(mime, data, limit, env=env, signal=signal),
            detect_role=lambda mime, data: image_prep.detect_reference_role(mime, data, env=env, signal=signal), env=env)
        signal.check()
        return result

    def receipt(task_id):
        # Persist an accepted task even if cancellation raced the submission.
        if on_task:
            on_task(task_id)
        signal.check()
        return task_id

    if env.get('MOCK_GENERATION') == '1':
        signal.wait(700)
        saved = {'url': deps.mock_placeholder(identifier, prompt, ratio, model), 'aspectRatio': ratio}
        if nb3_interactions.uses_session(item) and not item.task_id and on_task:
            on_task('mock-nb3-' + identifier, interaction_expires_at=deps.now() + nb3_interactions.TTL_MS)
    elif provider == 'seedream':
        assembled = deps.seedream_resolve(prompt, assets(), references, model)
        prepared = deps.seedream_prepare(assembled['references'], identifier, signal=signal, user_id=item.user_id)
        options = getattr(item, 'submission_input', None) or {}
        reported = {}
        try:
            data = deps.seedream_generate({'prompt': assembled['prompt'], 'aspectRatio': ratio, 'model': model,
                'resolution': resolution, 'references': prepared['urls'], 'layers': options.get('layers'),
                'background': options.get('background'), 'onUsage': reported.update}, signal=signal, env=env)
            layered = isinstance(data, dict)
            saved = save(data['base'] if layered else data, 'png')
            if not saved.get('width') or not saved.get('height'):
                raise ValueError('Seedream output dimensions could not be read.')
            if layered:
                layers = store_layers(deps, identifier, data['layers'], signal)
        except Exception as error:
            if reported:
                # The call returned, so it is billed for what it generated however this job ends.
                error.billing = seedream_billing(item, reported)
            raise
        reconciled = provider_cost.seedream_usage_cost(model, reported, at=job_time(item)) if reported else None
        if reconciled is not None:
            cost, basis, usage = reconciled, cost_basis.RECONCILED, reported
        else:
            pricing = deps.pricing if deps.pricing is not None else deps.read_pricing()
            cost = compute_cost({'model': model, 'width': saved['width'], 'height': saved['height'],
                'referenceCount': len(prepared['stable']),
                'submissionInput': {'layers': options['layers']} if layered else None,
                'outputImages': 1 + len(data['layers']) if layered else None}, pricing, at=job_time(item))
            basis = cost_basis.ESTIMATED
    elif provider == 'higgsfield':
        task_id = item.task_id
        if not task_id:
            assembled = assemble(False)
            nano = definition.get('higgsfieldTool') == 'nano-banana'
            media_ids = []
            for ref in references if nano else references[:1]:
                signal.check()
                raw = deps.storage().read_as_base64(ref)
                prepared = deps.prepare(raw['mimeType'], raw['data'])
                media_ids.append(deps.higgsfield_upload(prepared['data'], prepared['mimeType'], signal=signal))
            payload = {'model': model, 'prompt': assembled['instruction'], 'aspectRatio': ratio,
                       'mediaIds': media_ids or None}
            payload.update({'resolution': (resolution or '2K').lower()} if nano else {'quality': '1.5k' if resolution == '1K' else '2k'})
            task_id = receipt(deps.higgsfield_submit(payload, signal=signal))
        done = deps.higgsfield_await(task_id, TASK_WAIT_MS, signal=signal)
        if done.get('status') != 'succeeded' or not done.get('url'):
            raise task_ended(done, 'Higgsfield image generation failed.', 'higgsfield', task_id)
        saved = save(fetch(done['url']), 'png')
    elif provider == 'kling':
        task_id = item.task_id
        if not task_id:
            built = deps.kling_build(assemble(), model)
            ref = built.get('reference')
            refs = [deps.kling_prepare(ref['mimeType'], ref['data'])] if ref else []
            task_id = receipt(deps.kling_submit({'model': model, 'prompt': built['prompt'],
                'aspectRatio': ratio, 'resolution': resolution, 'references': refs}, signal=signal, env=env))
        wait_ends = deps.monotonic() + TASK_WAIT_MS / 1000
        while True:
            signal.check()
            done = deps.kling_resolve(task_id, signal=signal, env=env)
            if done.get('status') == 'succeeded':
                break
            if done.get('status') == 'failed':
                raise task_ended(done, 'Kling image generation failed.', 'kling', task_id)
            if deps.monotonic() >= wait_ends:
                raise task_pending()
            signal.wait(3000)
        reconciled = kling_units_to_cents(done.get('unitDeduction'))
        if reconciled is not None:
            cost, basis = reconciled, 'reconciled'
        saved = save(fetch(done['url']), 'png')
    elif provider == 'openai':
        result = deps.openai_generate({'model': model, 'assembled': assemble(), 'aspectRatio': ratio,
            'resolution': resolution, 'options': item.submission_input}, signal=signal, env=env)
        saved = save(result['content'], 'png')
        pricing = deps.pricing if deps.pricing is not None else deps.read_pricing()
        reconciled = openai_token_cost(model, result.get('usage'), pricing)
        if reconciled is not None:
            cost, basis = reconciled, 'reconciled'
    else:
        submission = getattr(item, 'submission_input', None) or {}
        options = submission.get('generationOptions', {})
        task = submission.get('task')
        mask_edit = submission.get('maskEdit')
        layers_opt = submission.get('layers')
        session = nb3_interactions.uses_session(item)
        followup = bool(submission.get('threadParentId'))
        if task == 'UPSCALE':
            # Direct UPSCALE forbids any text prompt; pass only the source image(s).
            if not references:
                raise ValueError('UPSCALE requires a source reference image.')
            raw_images = [deps.storage().read_as_base64(ref) for ref in references]
            size = resolution if resolution in ('2K', '4K', '8K') else '2K'
            payload = {'assembled': {'groups': [{'header': '', 'images': raw_images}], 'instruction': ''},
                       'imageSize': size, 'modelDisplay': model, 'task': 'UPSCALE'}
            count = 1
        else:
            assembled = ({'groups': [], 'instruction': prompt} if followup or (session and item.task_id) else
                         assemble(with_ratio=not (options.get('dimensions') or options.get('automaticAspect'))))
            media_parts = []
            files = [] if followup or (session and item.task_id) else submission.get('generationReferenceFiles') or []
            for index, ref in enumerate(files):
                signal.check()
                media = deps.storage().read_as_base64(ref, max_bytes=REFERENCE_FILE_BYTES)
                media_parts.append({'text': f'VIDEO OR DOCUMENT REFERENCE {index + 1}'})
                media_parts.append({'inlineData': media})
            size = '8K' if resolution == '8K' and '8K' in capability(model, 'resolutions', []) else '4K' if resolution == '4K' else '2K' if resolution in ('2K', '1080p') else '1K'
            advanced = bool(capability(model, 'generationControls', None)) and advanced_request(options, size)
            payload = {'assembled': assembled, 'aspectRatio': ratio, 'imageSize': size, 'modelDisplay': model, 'seed': seed,
                       'options': options, 'mediaParts': media_parts}
            if mask_edit:
                from .mask_regions import base_image
                fitted = gemini.fit_mask_edit(deps.storage().read_as_base64(base_image(item, mask_edit['baseImage'])),
                                              deps.storage().read_as_base64(mask_edit['mask']))
                payload['maskEdit'] = {'baseImage': fitted[0], 'mask': fitted[1]}
            if task:
                payload['task'] = task
            if layers_opt:
                payload['layers'] = layers_opt
            count = 1 if (session or followup or mask_edit or task or layers_opt or advanced) else (bounded_best_of(env.get('FACE_BEST_OF'), size) if assembled.get('judgeFace') else 1)
        def generate():
            task_id = item.task_id
            if followup and not task_id:
                from .image_threads import parent_for_execution
                parent = parent_for_execution(item)
                if submission.get('threadSeed'):
                    payload['mediaParts'] = [{'inlineData': deps.storage().read_as_base64(parent.url)}]
                else:
                    payload['previousInteractionId'] = parent.task_id
            if not session:
                return deps.gemini_generate(payload, signal=signal, env=env)
            if not task_id:
                started = deps.now()
                accepted = deps.interaction_create(payload, signal=signal, env=env)
                task_id = accepted['id']
                # Use the provider's creation time, with a conservative pre-request fallback.
                from datetime import datetime
                try:
                    created = int(datetime.fromisoformat(accepted['created'].replace('Z', '+00:00')).timestamp() * 1000)
                except (KeyError, ValueError, TypeError):
                    created = started
                if on_task:
                    on_task(task_id, interaction_expires_at=created + nb3_interactions.TTL_MS)
                signal.check()
            done = deps.interaction_retrieve(task_id, signal=signal, env=env)
            state = done.get('status')
            if state in ('queued', 'in_progress'):
                raise task_pending()
            if state == 'cancelled':
                return {'cancelled': True}
            if state != 'completed':
                raise task_ended({'error': 'NB3 interaction ended without an image.'},
                                 'NB3 interaction failed.', 'gemini', task_id)
            return nb3_interactions.image_result(done)

        responses = []
        if count > 1:
            with deps.temporary_directory(prefix='veevee-best-of-') as directory:
                candidates, errors = [], []
                for index in range(count):
                    signal.check()
                    try:
                        result = deps.gemini_generate({**payload, 'seed': seed + index if seed is not None else None}, signal=signal, env=env)
                        responses.append(result.get('responseBytes'))
                        signal.check()
                        path = Path(directory) / f'candidate-{index}.bin'
                        path.write_bytes(base64.b64decode(result['base64'], validate=True))
                        candidates.append((path, result['mimeType']))
                        del result
                    except Exception as error:
                        errors.append(error)
                        try:
                            signal.check()
                        except Exception:
                            if candidates or any(getattr(seen, 'may_have_submitted', True) is not False for seen in errors):
                                raise
                            raise error
                if not candidates:
                    raise errors[0] if errors else RuntimeError('Image generation failed.')
                cost *= len(candidates)
                composite = env.get('JUDGE_COMPOSITE') == '1'
                judge = deps.judge_candidate if composite else deps.judge_identity
                scores = []
                for path, mime in candidates:
                    signal.check()
                    candidate = {'mimeType': mime, 'data': base64.b64encode(path.read_bytes()).decode()}
                    scores.append(judge(assembled['judgeFace'], candidate, signal=signal, env=env))
                    del candidate
                best = face_judge.select_best_candidate(scores, 8) if composite else max(range(len(scores)), key=lambda index: scores[index] if scores[index] is not None else -1)
                judge_score = scores[best] if composite else {'identity': scores[best]} if scores[best] is not None else None
                path, mime = candidates[best]
                encoded = base64.b64encode(path.read_bytes()).decode()
        else:
            result = generate()
            if result.get('cancelled'):
                return {'status': 'cancelled', 'cancellation_state': 'confirmed',
                        'cost_basis': cost_basis.CANCELLED_BILLING_UNCONFIRMED, 'updated_at': deps.now()}
            responses.append(result.get('responseBytes'))
            encoded, mime = result['base64'], result['mimeType']
            if result.get('svgBase64'):
                signal.check()
                svg_bytes = base64.b64decode(result['svgBase64'], validate=True)
                svg_url = deps.storage().upload_buffer(svg_bytes, f'generations/{identifier}/layers/{uuid4().hex}.svg', 'svg')
                layers = [{'url': svg_url, 'mimeType': 'image/svg+xml', 'label': 'Editable SVG', 'zIndex': 0}]
            elif result.get('layers'):
                layer_items = [{'content': base64.b64decode(layer['base64'], validate=True), 'zIndex': layer.get('zIndex', idx)}
                               for idx, layer in enumerate(result['layers'])]
                layers = store_layers(deps, identifier, layer_items, signal)
            if layers_opt:
                pricing = deps.pricing if deps.pricing is not None else deps.read_pricing()
                cost = compute_cost({'model': model, 'resolution': size, 'hasReferenceImage': bool(references),
                                     'submissionInput': {'layers': layers_opt, 'generationOptions': options},
                                     'outputImages': 1 + len(layers or [])}, pricing, at=job_time(item))
            details = {'generatedText': result.get('text'), 'thoughtSummaries': result.get('thoughtSummaries'),
                       'additionalImages': [save(base64.b64decode(image['data'], validate=True), 'jpg' if image.get('mimeType') == 'image/jpeg' else 'png')
                                            for image in (result.get('images') or [])[:-1]],
                       **{key: result.get(key) for key in ('groundingSources', 'groundingSupports', 'searchEntryPoint')},
                       'interactionBytes': result.get('responseBytes') if session else None}
            usage = {key: value for key, value in details.items() if value} or None
        if env.get('POST_CRISPEN') == '1' and not capability(model, 'generationControls', None):
            signal.check()
            sharpened = deps.crispen(mime, encoded)
            encoded, mime = sharpened['data'], sharpened['mimeType']
        saved = save(base64.b64decode(encoded, validate=True), 'jpg' if 'jpeg' in mime else 'png')
        gemini_logger.info(json.dumps({'event': 'gemini_image_finished', 'version': 1, 'generationId': identifier, 'model': model,
            'imageSize': size, 'aspectRatio': ratio, 'responseBytes': responses, 'width': saved.get('width'),
            'height': saved.get('height')}))
    signal.check()
    return {'status': 'succeeded', 'url': saved['url'], 'aspect_ratio': saved['aspectRatio'],
            'cost_cents': cost, 'cost_basis': basis, 'seed': seed, 'judge_score': judge_score, 'updated_at': deps.now(),
            **({'layers': layers} if layers is not None else {}), **({'provider_usage': usage} if usage else {})}
