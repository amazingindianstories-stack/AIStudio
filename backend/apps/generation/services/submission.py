"""Submitting and pricing new generations, shared by the web views and agent tools.

Each entry point takes the acting user and the request values and applies every rule the web API applies:
reference resolution, validation, model availability, pricing, idempotency receipts and the paid guard. A caller
never re-implements one. Success returns the public generation item (or a quote). A refusal raises ``Refused``
with the exact status and body the web API answers with, and a machine ``code`` for callers outside HTTP.
``paid_guard.PaidBudgetHold`` passes through unchanged; the web API answers it as 409 (``paid_guard.wrap_wsgi``).

Only the leased generation worker calls a provider: nothing here submits paid work.
"""
import copy
import logging
import re
import uuid
from apps.common.javascript import truthy
from apps.common.leases import now_ms
from apps.common.responses import log_activity
from apps.library.services import idempotency
from apps.media.images import save_reference_images
from apps.media.storage import get_storage, MediaTooLargeError
from apps.media.uploads import UploadError
from ..cost_basis import user_price
from ..model_registry import model_definition, capability
from ..models import Generation
from ..references import resolve_submission_references, InvalidReference
from ..serialization import camel, generation_item
from . import enqueue
from .deadline import with_queue_execution_deadline, QueueExecutionCapacityError
from .paid_guard import PaidBudgetHold
from .pricing import read_pricing, compute_cost
from .upscale_validation import validate_upscale_request, validate_source, inspect_image, aspect_ratio, validate_output_area, InvalidUpscaleRequest, MAX_BYTES
from .upscale_validation import validate_video_upscale_request, inspect_video_source, video_source_key, video_upscale_cost, validate_prores_size

STATUS_CODES = {400: 'INVALID_REQUEST', 404: 'NOT_FOUND', 429: 'CAPACITY_BUSY', 500: 'INTERNAL_ERROR'}


class Refused(Exception):
    """A submission the web API answers with ``status`` and ``body``; ``body`` None is an empty 500."""

    def __init__(self, status, body=None, *, code=None, headers=None):
        super().__init__(body['error'] if body else 'Internal error.')
        self.status, self.body, self.headers = status, body, headers or {}
        self.code = code or (body or {}).get('code') or STATUS_CODES.get(status, 'INVALID_REQUEST')


def invalid(error):
    """The 400 an invalid request gets; an unavailable model keeps the same body with its own code."""
    return Refused(400, {'error': str(error)}, code='MODEL_UNAVAILABLE' if isinstance(error, enqueue.ModelUnavailable) else None)


IDEMPOTENCY_KEY = re.compile(r'^[A-Za-z0-9_.:-]{8,128}$')


def receipt_key(raw, user_id):
    """Per-user receipt key for a submission; a replay returns the first result."""
    if not raw:
        return None
    raw = raw.strip()
    if not IDEMPOTENCY_KEY.match(raw):
        raise Refused(400, {'error': 'Invalid Idempotency-Key header.'})
    return f'generation-enqueue:{user_id}:{raw}'


def refuse_hidden_project(actor, body=None, source=None):
    """A request that targets, or reads from, a project the actor may not see is a 404, as for a missing one."""
    from apps.projects import visibility
    values = body if isinstance(body, dict) else {}
    project, folder = values.get('projectId'), values.get('folderId')
    if (project and not visibility.can_see(actor, project)) or (folder and not visibility.can_see_folder(actor, folder)) \
            or (source is not None and source.project_id and not visibility.can_see(actor, source.project_id)):
        raise Refused(404, {'error': 'Project not found.', 'code': 'NOT_FOUND'})


def validated_generation(actor, kind, body):
    """Resolve references and validate an image or video request: (resolved values, validated item)."""
    refuse_hidden_project(actor, body)
    try:
        data = resolve_submission_references(body, actor.id)
        # Magnific models are upscales with their own durable source and params.
        if (model_definition(data.get('model')) or {}).get('kind') == 'upscale':
            raise enqueue.InvalidRequest('Upscale models run from the Upscale composer.')
        item = enqueue.image_input(data, actor.id) if kind == 'image' else enqueue.video_input(data, actor.id)
    except UploadError as error:
        raise Refused(error.status, {'error': error.code}) from None
    except (enqueue.InvalidRequest, InvalidReference) as error:
        raise invalid(error) from None
    except Exception:
        raise Refused(500) from None
    return data, item


def quote_generation(actor, kind, body):
    """Validate an image or video request as submit_generation does and price it; nothing is stored or queued.

    Reference bytes (sizes, audio lengths, portraits) are checked only at submission.
    """
    data, item = validated_generation(actor, kind, body)
    try:
        cost = enqueue.quote_image(item, data, actor.id) if kind == 'image' else enqueue.quote_video(item, data, actor.id)
    except enqueue.FramesWithReferencesRejected as error:
        raise Refused(400, {'error': str(error), 'code': 'FRAMES_WITH_REFERENCES'}) from None
    except enqueue.InvalidRequest as error:
        raise invalid(error) from None
    except Exception:
        raise Refused(500, {'error': 'Failed to price the generation request.'}) from None
    regions = ((item.get('submissionInput') or {}).get('maskEdit') or {}).get('regions')
    if regions:
        # One paid edit per tagged region; cost is already the sum, the price is the per-edit price times the count.
        count = len(regions)
        return {'kind': kind, 'model': item['model'], 'costCents': cost,
                'priceCents': count * user_price(item['model'], cost // count), 'generationCount': count}
    return {'kind': kind, 'model': item['model'], 'costCents': cost, 'priceCents': user_price(item['model'], cost)}


class AdmissionRefused(Exception):
    """``admit`` refused the submission; nothing was stored. ``error`` is what it raised."""

    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


def submit_generation(actor, kind, body, *, idempotency_key=None, origin=None, admit=None, thread_parent=None):
    """Queue an image or video generation for ``actor`` and return its public item.

    ``idempotency_key`` is the client's raw key: a repeat with the same key and values returns the first
    generation instead of queueing a second billable job. Agent callers pass ``origin`` (the row's
    ``created_via``/``mcp_*`` fields) and ``admit(values)``, which runs with the priced values and new ``id`` in the transaction
    that creates the row; whatever it raises comes back as ``AdmissionRefused``. The web passes neither.
    """
    submitted = copy.deepcopy(body)
    data, item = validated_generation(actor, kind, body)
    if thread_parent is not None:
        item.update(imageThreadId=str(thread_parent.image_thread_id), imageParentId=str(thread_parent.id))
        from ..providers.nb3_interactions import followup_session
        item['submissionInput'].update(followup_session(thread_parent, item.get('resolution'),
                                                        item['submissionInput'].get('generationOptions') or {}),
                                       threadParentId=str(thread_parent.id), threadId=str(thread_parent.image_thread_id))
    key = receipt_key(idempotency_key, actor.id)
    identifier, now = uuid.uuid4(), now_ms()
    try:
        prepared = enqueue.prepare_image(item, data, str(identifier), actor.id) if kind == 'image' else enqueue.prepare_video(item, data, str(identifier), actor.id)
    except enqueue.PortraitUnavailable as error:
        raise Refused(400, {'error': str(error), 'code': 'PORTRAIT_UNAVAILABLE', 'referenceIndex': error.reference_index}) from None
    except enqueue.ReferenceAudioRejected as error:
        raise Refused(400, {'error': str(error), 'code': 'REFERENCE_AUDIO_DURATION', 'audioIndex': error.audio_index}) from None
    except enqueue.ReferenceVideoRejected as error:
        raise Refused(400, {'error': str(error), 'code': 'REFERENCE_VIDEO_DURATION'}) from None
    except enqueue.FramesWithReferencesRejected as error:
        raise Refused(400, {'error': str(error), 'code': 'FRAMES_WITH_REFERENCES'}) from None
    except enqueue.ReferenceImageRejected as error:
        raise Refused(400, {'error': str(error), 'code': 'REFERENCE_IMAGE_SIZE', 'referenceIndex': error.reference_index}) from None
    except enqueue.InvalidRequest as error:
        raise invalid(error) from None
    except Exception:
        raise Refused(500, {'error': 'Failed to prepare the generation request.'}) from None
    try:
        # A repeated submission (double click, transport retry) with the same key
        # waits for the first one and returns its generation instead of queueing
        # a second billable job. Prepared values are not part of the fingerprint.
        created = {}
        def submit():
            if ((prepared.get('submissionInput') or {}).get('maskEdit') or {}).get('regions'):
                from .mask_regions import persist_chain
                created['item'] = persist_chain({**item, **prepared, **origin_values(origin), 'id': str(identifier),
                    'status': 'queued', 'userId': str(actor.id), 'createdAt': now, 'updatedAt': now}, admit)
                return {'id': created['item']['id']}
            admitted(admit, {**item, **prepared, 'id': str(identifier)})
            created['item'] = enqueue.finish_enqueue({**item, **origin_values(origin)}, prepared, identifier, now, actor.id)
            return {'id': created['item']['id']}
        receipt = idempotency.execute('GENERATION_ENQUEUE_' + kind.upper(), submitted, submit,
            actor_id=actor.id, idempotency_key=key)
        if 'item' in created:
            return created['item']
        # The receipt holds only the id; reply with the generation's current state.
        return generation_item(Generation.objects.get(pk=receipt['id']))
    except idempotency.OrganizationError as error:
        raise receipt_refused(error) from None
    except (PaidBudgetHold, AdmissionRefused):
        raise
    except Exception:
        message = 'Failed to save the generation request. Please try again or contact an administrator.' if kind == 'video' else 'Failed to save the generation request.'
        raise Refused(500, {'error': message}) from None


def origin_values(origin):
    """Row fields (``created_via``, ``mcp_token_id``, ``mcp_client_id``) in the item's camelCase form."""
    return {camel(name): value for name, value in (origin or {}).items()}


def draft_source(actor, source_generation_id):
    """The Seedance 2.5 draft a final renders from, once it is eligible."""
    if not isinstance(source_generation_id, str) or not source_generation_id:
        raise Refused(400, {'error': 'sourceGenerationId is required.'})
    try:
        source = Generation.objects.filter(pk=source_generation_id).first()
    except Exception:
        raise Refused(500) from None
    refuse_hidden_project(actor, source=source)
    try:
        # Shared studio: any signed-in user may finalize an eligible draft; the
        # final is a new generation billed to the requesting user.
        error = enqueue.validate_draft(source)
    except Exception:
        raise Refused(500) from None
    if error:
        raise Refused(400 if source else 404, {'error': error})
    try:
        enqueue.refuse_unavailable(source.model, 'video')
    except enqueue.ModelUnavailable as error:
        raise invalid(error) from None
    return source


def quote_finalize(actor, source_generation_id, *, resolution='1080p'):
    """Price the final of a Seedance 2.5 draft exactly as ``finalize_draft`` would queue it; nothing is stored.

    Returns the priced values an agent's budget needs (``duration``, ``resolution``, ``referenceVideos``).
    """
    source = draft_source(actor, source_generation_id)
    try:
        item = enqueue.build_final(source, actor.id, resolution=resolution)
    except ValueError as error:
        raise invalid(error) from None
    except Exception:
        raise Refused(500, {'error': 'Failed to price the final render.'}) from None
    return {'kind': 'video', 'model': item['model'], 'costCents': item['costCents'], 'priceCents': user_price(item['model'], item['costCents']),
            'duration': item.get('duration'),
            'resolution': item['resolution'], 'referenceVideos': item.get('referenceVideos')}


def admitted(admit, values):
    """Run an agent caller's ``admit(values)`` in the row's transaction; whatever it raises becomes ``AdmissionRefused``."""
    if admit is None:
        return
    try:
        admit(values)
    except Exception as error:
        raise AdmissionRefused(error) from error


def receipt_refused(error):
    return Refused(error.status, {'error': str(error), 'code': error.code})


def finalize_draft(actor, source_generation_id, *, resolution='1080p', idempotency_key=None, origin=None, admit=None):
    """Queue the explicitly chosen final of a Seedance 2.5 draft (1080p by default), billed to ``actor``, and return its public item.

    Agent callers pass ``idempotency_key``, ``origin`` and ``admit`` as for ``submit_generation``; reusing an
    in-flight final admits and charges nothing. The web passes none of them.
    """
    source = draft_source(actor, source_generation_id)
    if resolution not in ('1080p', '4k'):
        raise Refused(400, {'error': 'Seedance 2.5 final resolution must be 1080p or 4k.'})
    key = receipt_key(idempotency_key, actor.id)
    try:
        # One in-flight final per draft and resolution: concurrent requests (double clicks,
        # other tabs or users) serialize on the source row and reuse a queued or
        # running final instead of submitting a second billable render. Once a
        # final has finished, finalizing the same draft again is deliberate.
        found = {}
        def queue():
            Generation.objects.select_for_update().filter(pk=source.id).first()
            existing = (Generation.objects.filter(source_generation_id=source.id, draft_task_id=source.task_id, resolution=resolution,
                        status__in=['queued', 'running']).order_by('created_at').first())
            if existing is not None:
                found['row'] = existing
                return {'id': str(existing.id)}
            item = enqueue.build_final(source, actor.id, resolution=resolution)
            admitted(admit, item)
            found.update(row=enqueue.persist({**item, **origin_values(origin)}), item=item)
            return {'id': item['id']}
        receipt = idempotency.execute('GENERATION_FINALIZE', {'sourceGenerationId': source_generation_id, **({'resolution': resolution} if resolution != '1080p' else {})}, queue,
                                      actor_id=actor.id, idempotency_key=key)
        if 'item' in found:
            item = found['item']
            log_activity(actor.id, 'generate', {'id': item['id'], 'kind': 'video', 'model': source.model, 'costCents': item['costCents'], 'sourceGenerationId': str(source.id)})
        return generation_item(found.get('row') or Generation.objects.get(pk=receipt['id']))
    except (PaidBudgetHold, AdmissionRefused):
        raise
    except idempotency.OrganizationError as error:
        raise receipt_refused(error) from None
    except Exception:
        raise Refused(500, {'error': 'Failed to queue the final render.'}) from None


def image_upscale_cost(model):
    cost = next((row['unitCostCents'] for row in read_pricing() if row['model'] == model), None)
    if not enqueue.integer(cost):
        raise ValueError(f'Pricing is not configured for {model}.')
    return cost


def quote_upscale(actor, body, *, origin):
    """Validate a direct image or Magnific upscale as ``submit_upscale`` does and price it; nothing is stored or queued.

    A video source is probed, since its length and frame rate set the price; an image source's bytes are checked
    only at submission.
    """
    refuse_hidden_project(actor, body)
    try:
        data = resolve_submission_references(body, actor.id)
        if capability(data.get('model'), 'upscaleResolutions', None) and 'video' not in data:
            definition = model_definition(data['model'])
            enqueue.refuse_unavailable(definition['name'], 'image')
            target = direct_upscale_resolution(data)
            validate_source(data['image'], origin)
            cost = compute_cost({'model': definition['name'], 'resolution': target, 'hasReferenceImage': True}, read_pricing())
            return {'kind': 'image', 'model': definition['name'], 'costCents': cost,
                    'priceCents': user_price(definition['name'], cost)}
        if 'video' in data:
            validated = validate_video_upscale_request(data)
            enqueue.refuse_unavailable(validated['model'], 'upscale')
            validate_source(data['video'], origin)
            model, params = validated['model'], validated['params']
            meta = inspect_video_source('/api/media/' + video_source_key(data['video']), actor_id=actor.id)
            validate_prores_size(model, params, meta)
            cost = video_upscale_cost(model, params, meta, read_pricing())
            return {'kind': 'video', 'model': model, 'costCents': cost, 'priceCents': user_price(model, cost)}
        validated = validate_upscale_request(data)
        enqueue.refuse_unavailable(validated['model'], 'upscale')
        validate_source(data['image'], origin)
        cost = image_upscale_cost(validated['model'])
        return {'kind': 'image', 'model': validated['model'], 'costCents': cost, 'priceCents': user_price(validated['model'], cost)}
    except UploadError as error:
        raise Refused(error.status, {'error': error.code}) from None
    except (ValueError, InvalidReference) as error:
        raise invalid(error) from None
    except Exception:
        raise Refused(500, {'error': 'Failed to price the upscale request.'}) from None


def persist_upscale(actor, item, submitted, *, key, origin, admit):
    """Persist a priced upscale intent: ``(row, created)``. Agent callers add a receipt and ``admit`` in its transaction."""
    if key is None and origin is None and admit is None:
        return enqueue.persist(item), True
    found = {}
    def queue():
        admitted(admit, item)
        found['row'] = enqueue.persist({**item, **origin_values(origin)})
        return {'id': item['id']}
    receipt = idempotency.execute('GENERATION_UPSCALE', submitted, queue, actor_id=actor.id, idempotency_key=key)
    return (found['row'], True) if 'row' in found else (Generation.objects.get(pk=receipt['id']), False)


def with_source(intent, source_id):
    """The intent with the source generation an agent picked by id (additive; web and older intents have none)."""
    return {**intent, 'sourceGenerationId': source_id} if source_id else intent


def submit_upscale(actor, body, *, origin, idempotency_key=None, created_by=None, admit=None, source_id=None):
    """Queue a Magnific image or video upscale for ``actor`` and return its public item.

    ``origin`` is this site's own origin, the one source URL outside the media store that is accepted. Agent callers
    pass ``idempotency_key``, ``created_by`` (the row's agent origin fields) and ``admit`` as for ``submit_generation``,
    and ``source_id`` when they picked the source generation by id, which the intent records as ``sourceGenerationId``.
    The web passes none of them.
    """
    refuse_hidden_project(actor, body)
    submitted, key = copy.deepcopy(body), receipt_key(idempotency_key, actor.id)
    agent = dict(submitted=submitted, key=key, created_by=created_by, admit=admit, source_id=source_id)
    try:
        data = resolve_submission_references(body, actor.id)
        if 'video' in data:
            return video_upscale(actor, data, origin, **agent)
        if capability(data.get('model'), 'upscaleResolutions', None):
            return direct_image_upscale(actor, data, origin, **agent)
        validated = validate_upscale_request(data)
        enqueue.refuse_unavailable(validated['model'], 'upscale')
        validate_source(data['image'], origin)
    except (Refused, PaidBudgetHold, AdmissionRefused):
        raise
    except UploadError as error:
        raise Refused(error.status, {'error': error.code}) from None
    except Exception as error:
        raise invalid(error) from None
    try:
        raw, model, params = validated['image'], validated['model'], validated['params']
        prompt = enqueue.trim(enqueue.default(params.get('prompt'), data.get('prompt')))
        scale = enqueue.default(params.get('scaleFactor'), '2x')
    except Exception:
        raise Refused(500) from None
    identifier, now = uuid.uuid4(), now_ms()
    intent = None
    try:
        cost = image_upscale_cost(model)
        source = with_queue_execution_deadline(lambda signal: get_storage().read_as_base64(raw, max_bytes=MAX_BYTES), timeout_ms=15000)
        meta = inspect_image(source['data'], source['mimeType'])['meta']
        validate_output_area(model, params, meta)
        data_uri = f"data:{source['mimeType'].lower()};base64,{source['data']}"
        references = save_reference_images([data_uri], str(identifier))
        item = dict(id=str(identifier), kind='image', status='queued', prompt=prompt or f'{model} ({scale})',
            model=model, aspectRatio=aspect_ratio(meta['width'], meta['height']), resolution=scale,
            referenceImages=references, userId=str(actor.id), costCents=cost, costBasis='estimated', createdAt=now, updatedAt=now)
        for name in ('projectId', 'folderId'):
            if truthy(data.get(name)): item[name] = data[name]
        # Persist immutable parameters/reference before returning; only the
        # leased Python worker may perform billable submission.
        intent, created = persist_upscale(actor, {**item, 'submissionInput': with_source({'version': 1,
            'source': references[0], 'params': params}, source_id)},
            submitted, key=key, origin=created_by, admit=admit)
        if created:
            log_activity(actor.id, 'generate', {'id': str(identifier), 'kind': 'image', 'model': model, 'costCents': cost})
        return generation_item(intent)
    except AdmissionRefused:
        raise
    except idempotency.OrganizationError as error:
        raise receipt_refused(error) from None
    except Exception as error:
        if intent is not None:
            # upscale_submission.uncertain() has already marked an ambiguous submission; the
            # intent stays inspectable and is never resubmitted automatically.
            logging.getLogger('veevee.generation').error('upscale submission unresolved generation_id=%s error_type=%s', intent.id, type(error).__name__)
        if isinstance(error, PaidBudgetHold):
            raise
        if isinstance(error, QueueExecutionCapacityError):
            raise Refused(429, {'error': 'MEDIA_READ_CAPACITY_BUSY'}, headers={'Retry-After': '1'}) from None
        if isinstance(error, (InvalidUpscaleRequest, MediaTooLargeError)):
            raise invalid(error) from None
        raise Refused(500, {'error': 'Failed to start upscale generation.'}) from None


def direct_upscale_resolution(data):
    """The same source/target validation for direct-upscale quotes and submissions."""
    definition = model_definition(data.get('model'))
    model = definition['name']
    if not isinstance(data.get('image'), str) or not data['image'].strip():
        raise InvalidUpscaleRequest('Image source is required.')
    params = data.get('params') if isinstance(data.get('params'), dict) else {}
    resolutions = capability(model, 'upscaleResolutions', [])
    target = params.get('resolution') or resolutions[0]
    if target not in resolutions:
        raise InvalidUpscaleRequest(f'{model} upscale resolution must be one of {", ".join(resolutions)} (got {target!r}).')
    return target


def direct_image_upscale(actor, data, origin, *, submitted=None, key=None, created_by=None, admit=None, source_id=None):
    """Queue a synchronous direct UPSCALE job (e.g., Nano Banana 3) through the standard image executor."""
    definition = model_definition(data.get('model'))
    model = definition['name']
    enqueue.refuse_unavailable(model, 'image')
    target = direct_upscale_resolution(data)
    validate_source(data['image'], origin)
    identifier, now = uuid.uuid4(), now_ms()
    try:
        source = with_queue_execution_deadline(
            lambda signal: get_storage().read_as_base64(data['image'], max_bytes=MAX_BYTES), timeout_ms=15000)
        meta = inspect_image(source['data'], source['mimeType'])['meta']
        cost = compute_cost({'model': model, 'resolution': target, 'hasReferenceImage': True}, read_pricing())
        data_uri = f"data:{source['mimeType'].lower()};base64,{source['data']}"
        references = save_reference_images([data_uri], str(identifier))
        item = dict(id=str(identifier), kind='image', status='queued', prompt=f'Upscale ({target})',
                    model=model, aspectRatio=aspect_ratio(meta['width'], meta['height']), resolution=target,
                    referenceImages=references, userId=str(actor.id), costCents=cost, costBasis='estimated',
                    createdAt=now, updatedAt=now)
        for name in ('projectId', 'folderId'):
            if truthy(data.get(name)):
                item[name] = data[name]
        intent, created = persist_upscale(
            actor, {**item, 'submissionInput': with_source({'task': 'UPSCALE'}, source_id)},
            submitted, key=key, origin=created_by, admit=admit)
        if created:
            log_activity(actor.id, 'generate', {'id': str(identifier), 'kind': 'image', 'model': model, 'costCents': cost})
        return generation_item(intent)
    except (AdmissionRefused, PaidBudgetHold):
        raise
    except idempotency.OrganizationError as error:
        raise receipt_refused(error) from None
    except QueueExecutionCapacityError:
        raise Refused(429, {'error': 'MEDIA_READ_CAPACITY_BUSY'}, headers={'Retry-After': '1'}) from None
    except (InvalidUpscaleRequest, MediaTooLargeError) as error:
        raise invalid(error) from None
    except Exception:
        raise Refused(500, {'error': 'Failed to start upscale generation.'}) from None


def video_upscale(actor, data, origin, *, submitted=None, key=None, created_by=None, admit=None, source_id=None):
    """Queue a Magnific video upscale. No copy of the source and no provider call here."""
    validated = validate_video_upscale_request(data)
    enqueue.refuse_unavailable(validated['model'], 'upscale')
    validate_source(data['video'], origin)
    model, params = validated['model'], validated['params']
    source = '/api/media/' + video_source_key(data['video'])
    identifier, now = uuid.uuid4(), now_ms()
    try:
        meta = inspect_video_source(source, actor_id=actor.id)
        validate_prores_size(model, params, meta)
        cost = video_upscale_cost(model, params, meta, read_pricing())
        item = dict(id=str(identifier), kind='video', status='queued', prompt=f"{model} ({params['resolution']})",
            model=model, aspectRatio=aspect_ratio(meta['width'], meta['height']), resolution=params['resolution'],
            duration=max(1, round(meta['durationSeconds'])), referenceVideos=[source], userId=str(actor.id),
            costCents=cost, costBasis='estimated', createdAt=now, updatedAt=now)
        for name in ('projectId', 'folderId'):
            if truthy(data.get(name)): item[name] = data[name]
        # Only the leased Python worker signs the source and submits it.
        intent = with_source({'version': 1, 'source': source, 'params': params, 'sourceMeta': meta}, source_id)
        row, created = persist_upscale(actor, {**item, 'submissionInput': intent}, submitted, key=key, origin=created_by, admit=admit)
        if created:
            log_activity(actor.id, 'generate', {'id': str(identifier), 'kind': 'video', 'model': model, 'costCents': cost})
        return generation_item(row)
    except InvalidUpscaleRequest as error:
        raise invalid(error) from None
    except AdmissionRefused:
        raise
    except idempotency.OrganizationError as error:
        raise receipt_refused(error) from None
    except Exception as error:
        logging.getLogger('veevee.generation').exception('video upscale enqueue failed generation_id=%s', identifier)
        if isinstance(error, PaidBudgetHold):
            raise
        raise Refused(500, {'error': 'Failed to start upscale generation.'}) from None
