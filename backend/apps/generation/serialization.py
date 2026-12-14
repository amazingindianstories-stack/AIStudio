"""Current rowToItem public shape; provider_responses is never exposed."""
from uuid import UUID

REQUIRED = ('id', 'kind', 'status', 'prompt', 'model', 'aspect_ratio',
            'depth_reap_attempts', 'is_favorite', 'flagged', 'created_at', 'updated_at')
OPTIONAL = ('resolution', 'duration', 'url', 'poster', 'reference_images', 'reference_videos',
    'reference_audios', 'error', 'moderation_blocked', 'task_id', 'submitted_at',
    'provider_created_at', 'provider_updated_at', 'completed_at', 'last_poll_at', 'next_poll_at',
    'callback_received_at', 'provider_status', 'worker_lease_id', 'worker_lease_until',
    'last_poll_error_at', 'generate_audio', 'draft_mode', 'bitrate_mode', 'video_task_mode',
    'progress_percent', 'progress_message', 'track_characters', 'depth_claim_id',
    'depth_claim_worker_id', 'project_id', 'folder_id', 'user_id', 'cost_cents', 'seed',
    'candidate_task_ids', 'continuation_frame_url', 'last_frame_url', 'favorited_at',
    'flagged_at', 'flag_reason', 'judge_score', 'layers', 'media_missing_at',
    'image_thread_id', 'image_parent_id', 'interaction_expires_at')


def camel(name):
    first, *rest = name.split('_')
    return first + ''.join(part.title() for part in rest)


def value(row, name):
    result = getattr(row, name)
    return str(result) if isinstance(result, UUID) else result


def generation_item(row, filename=None):
    result = {camel(name): value(row, name) for name in REQUIRED}
    for name in OPTIONAL:
        item = value(row, name)
        if item is not None:
            result[camel(name)] = public_error(row, item) if name == 'error' else item
    for name in ('source_generation_id', 'draft_task_id'):
        result[camel(name)] = value(row, name)
    for name, fallback in [('poll_attempts', 0), ('poll_error_count', 0), ('location_version', 1)]:
        item = value(row, name)
        result[camel(name)] = fallback if item is None else item
    from .cost_basis import ALL, ESTIMATED, item_price
    # costCents is the provider cost, priceCents what the user is charged (cost plus the model's margin at creation).
    result['costBasis'] = row.cost_basis if row.cost_basis in ALL else ESTIMATED
    result['priceCents'] = item_price(row)
    if row.price_credit_cents:
        result['priceCreditCents'] = row.price_credit_cents   # already taken off priceCents
    from .services.cancellation import can_cancel
    result['canCancel'] = can_cancel(row)
    result['cancellationState'] = row.cancellation_state
    if filename is None and (row.permanent_name or not row._state.adding):
        from apps.library.filenames import batch_resolve_generation_filenames, resolve_extension
        filename = (row.permanent_name + '.' + resolve_extension(row.kind, row.url)) if row.permanent_name else (
            batch_resolve_generation_filenames([row.id]).get(str(row.id), {}).get('filename'))
    if filename:
        result['filename'] = filename
    if row.continuation_frame_url is not None:
        result['firstFrameUrl'] = row.continuation_frame_url
    # Magnific upscales reopen and regenerate with their exact validated parameters.
    if row.model.startswith('Magnific ') and isinstance(row.submission_input, dict) and isinstance(row.submission_input.get('params'), dict):
        result['upscaleParams'] = row.submission_input['params']
    # GPT Image 2.5 rows reopen and regenerate with their stored quality and background.
    if row.kind == 'image' and isinstance(row.submission_input, dict):
        for key, name in (('quality', 'imageQuality'), ('background', 'imageBackground')):
            if isinstance(row.submission_input.get(key), str):
                result[name] = row.submission_input[key]
        if isinstance(row.submission_input.get('layers'), dict):
            result['imageLayers'] = row.submission_input['layers']
    if row.kind == 'image' and isinstance(row.submission_input, dict) and isinstance(row.submission_input.get('generationOptions'), dict):
        result['imageGenerationOptions'] = row.submission_input['generationOptions']
        if row.submission_input.get('generationReferenceFiles'):
            result['imageReferenceFiles'] = row.submission_input['generationReferenceFiles']
        if row.submission_input['generationOptions'].get('background'):
            result['imageBackground'] = row.submission_input['generationOptions']['background']
    if row.kind == 'image' and isinstance(row.submission_input, dict) and row.submission_input.get('maskEdit'):
        result['imageMask'] = row.submission_input['maskEdit']
        from .services.mask_regions import chain, rows, public_steps
        if chain(row):
            result['maskChain'] = chain(row)
            result['maskSteps'] = public_steps(row)
            result['imageMask'] = {'baseImage': rows(row).first().submission_input['maskEdit']['baseImage'],
                'regions': [{'tag': chain(step)['tag'], 'instruction': chain(step)['instruction'],
                             'mask': step.submission_input['maskEdit']['mask']} for step in rows(row)]}
    # Transcriptions list under their file name, as the transcription response describes them.
    if row.kind == 'audio' and isinstance(row.submission_input, dict) and row.submission_input.get('operation') == 'audio-transcription':
        original = row.submission_input.get('originalName')
        result['productionMetadata'] = {'type': 'audio-transcription', 'originalName': original if isinstance(original, str) else 'audio',
                                        'transcript': row.prompt, 'sourceAudio': (row.reference_audios or [None])[0]}
    return result


def public_error(row, diagnostic):
    """Provider/transport diagnostics are private, including historical rows (see failure_copy)."""
    from .failure_copy import public_message
    return public_message(row, diagnostic)


DETAIL_KEYS = ('generatedText', 'thoughtSummaries', 'additionalImages', 'groundingSources', 'groundingSupports', 'searchEntryPoint')


def generation_details(row):
    """Result details only the detail view reads (GET /api/history?ids=<id>&detail=1); list, realtime and cached
    items never carry them."""
    usage = row.provider_usage if isinstance(getattr(row, 'provider_usage', None), dict) else {}
    return {key: usage[key] for key in DETAIL_KEYS if usage.get(key)}
