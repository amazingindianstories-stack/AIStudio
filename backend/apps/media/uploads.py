import hashlib
import hmac
import json
import time
import re
import base64
import codecs
from uuid import uuid4
from django.conf import settings
from django.core.exceptions import ValidationError
from .keys import validate_key

PURPOSES = {
    'image-reference': ('uploads/image-reference', r'image/(jpeg|png|webp|tiff|gif|heic|heif|avif|bmp)$'),
    'audio-reference': ('uploads/audio-reference', r'audio/(mpeg|mp3|wav|x-wav|wave|ogg|webm|mp4|x-m4a|aac|flac)$'),
    'video-reference': ('uploads/video-reference', r'video/(mp4|quicktime|x-m4v|webm)$'),
    'depth-input': ('uploads/depth-input', r'video/(mp4|quicktime|x-m4v|webm)$'),
    'portrait': ('uploads/portrait', r'(image/(jpeg|png|webp|tiff|gif|heic|heif|avif|bmp)|video/(mp4|quicktime))$'),
    'material': ('uploads/material', r'image/(jpeg|png|webp|tiff|gif|heic|heif|avif|bmp)$'),
    'canvas': ('uploads/canvas', r'(image/(jpeg|png|webp|tiff|gif|heic|heif|avif|bmp|svg\+xml|vnd\.adobe\.photoshop|x-photoshop)|video/(mp4|quicktime|webm)|audio/(mpeg|wav|ogg|mp4|webm)|application/pdf)$'),
    # Talktrack recordings: the MediaRecorder video and its audio-only twin used for transcription.
    'talktrack': ('uploads/talktrack', r'(video/(webm|mp4)|audio/(webm|mp4|ogg))$'),
    # Agents tab attachments the agent reads (apps.agents.media); PDF and plain text are also Nano Banana 3 image
    # generation references (apps.generation.providers.gemini_options.REFERENCE_FILE_TYPES).
    'document-reference': ('uploads/document-reference',
        r'(application/pdf|text/plain|text/markdown|application/vnd\.openxmlformats-officedocument\.wordprocessingml\.document)$'),
}


def sign_upload(key, content_type):
    validate_key(key)
    payload = base64.urlsafe_b64encode(json.dumps({'key':key,'type':content_type,'exp':int(time.time())+1800},
        separators=(',',':')).encode()).decode().rstrip('=')
    signature = hmac.new(settings.AUTH_SECRET.encode(), ('upload:'+payload).encode(), hashlib.sha256).hexdigest()
    return payload + '.' + signature


def verify_upload(token):
    try:
        payload, signature = token.split('.')
        expected = hmac.new(settings.AUTH_SECRET.encode(), ('upload:'+payload).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature,expected):
            return None
        value = json.loads(base64.urlsafe_b64decode(payload + '='*(-len(payload)%4)))
        if type(value.get('exp')) is not int or value['exp'] < time.time():
            return None
        validate_key(value['key'])
        # depth-output/: the external depth worker's result upload (signed by /api/worker/depth/upload-url).
        if not value['key'].startswith(('uploads/','exports/','depth-output/')) or not isinstance(value['type'],str):
            return None
        return value
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None

# Versioned metadata handshake.
import logging
from datetime import timedelta
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from apps.common import leases
from .storage import FileSystemAdapter, GCSAdapter, MediaNotFoundError, S3Adapter

logger = logging.getLogger(__name__)

CHUNK_BYTES = 8 * 1024 * 1024
# A cancel records ``cancelling`` before it touches storage, so the sweep and a retry finish an interrupted one.
CANCELLED_STATES = ('cancelling', 'cancelled')
# Covers the 120 s body read of one chunk and the final copy into storage; an expired lease only stops serializing.
CHUNK_LEASE_MS = 10 * 60 * 1000
LIMITS = {'image-reference': 256*1024*1024, 'portrait': 256*1024*1024,
          'material': 256*1024*1024, 'canvas': 256*1024*1024,
          'audio-reference': 512*1024*1024, 'video-reference': 2*1024**3,
          'depth-input': 2*1024**3, 'talktrack': 2*1024**3, 'document-reference': 50*1024*1024}


class UploadError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


def _cipher():
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(
        ('upload-session:'+settings.AUTH_SECRET).encode()).digest()))


def _session_model():
    from .models import UploadSession
    return UploadSession


def _chunk_lease(row):
    return f'lease:upload-chunk:{row.id}'


def _owned_session(actor_id, session_id, *, locked=False):
    queryset = _session_model().objects
    if locked:
        queryset = queryset.select_for_update()
    row = queryset.filter(id=session_id, actor_id=actor_id).first()
    if not row:
        raise UploadError('UPLOAD_NOT_FOUND', 404)
    if row.state in CANCELLED_STATES:
        raise UploadError('UPLOAD_CANCELLED', 410)
    if not row.finalized_at and row.expires_at <= timezone.now():
        raise UploadError('UPLOAD_EXPIRED', 410)
    return row


def _read_adapters(storage):
    """The primary store, then the read fallbacks behind it (a fallback may itself be a service)."""
    pending, adapters = [storage.primary, storage.fallback], []
    while pending:
        adapter = pending.pop(0)
        if adapter is None:
            continue
        if hasattr(adapter, 'primary'):
            pending[:0] = [adapter.primary, adapter.fallback]
        else:
            adapters.append(adapter)
    return adapters


def _metadata(storage, key):
    if isinstance(storage.primary, (GCSAdapter, S3Adapter)):
        # An upload begun on the store that was primary before a switch (an S3 presigned PUT, then a move back to
        # GCS) holds its object there: finalize it from whichever store has it.
        missing = None
        for adapter in _read_adapters(storage):
            if hasattr(adapter, 'upload_metadata'):
                try:
                    return adapter.upload_metadata(key)
                except MediaNotFoundError as error:
                    missing = missing or error
        raise missing or MediaNotFoundError(key)
    media = storage.primary.open(key)
    try:
        return {'size': media.content_length, 'contentType': media.content_type}
    finally:
        media.stream.close()


def _local_path(storage, row):
    return storage.primary._path(str(row.id), 'upload-parts')


def session_result(row, storage, *, include_uri=False):
    result = {'version': 1, 'uploadId': str(row.id), 'referenceId': str(row.id),
              'key': row.key, 'purpose': row.purpose, 'contentType': row.content_type,
              'filename': row.filename,
              'byteSize': row.byte_size, 'expiresAt': row.expires_at.isoformat(),
              'state': 'ready' if row.finalized_at else row.state, 'chunkBytes': CHUNK_BYTES}
    if row.finalized_at:
        result['ref'] = '/api/media/'+row.key
    elif isinstance(storage.primary, FileSystemAdapter):
        part = _local_path(storage, row)
        result['uploadedBytes'] = part.stat().st_size if part.exists() else 0
        if not part.exists():
            try:
                result['uploadedBytes'] = _metadata(storage, row.key)['size']
            except MediaNotFoundError:
                pass
        if include_uri:
            result['uploadUrl'] = f'/api/uploads/{row.id}/local'
    elif include_uri and row.session_uri:     # server-side sessions (``store_upload``) have no browser session
        result['uploadUrl'] = _cipher().decrypt(row.session_uri.encode()).decode()
    if not row.finalized_at and _single_put(row, storage):
        # S3 takes the whole file in one presigned PUT, not Content-Range chunks.
        result.update(uploadProtocol='single-put', chunkBytes=row.byte_size)
    return result


def _is_gcs_session(uri):
    from .storage import validate_gcs_session_uri
    try:
        validate_gcs_session_uri(uri)
    except ValueError:
        return False
    return True


def _single_put(row, storage):
    """How the browser must send this session's bytes: the session's own URL decides, so an upload begun against S3
    still finishes as one PUT after the store moves back to GCS (and the reverse). Sessions without a browser URL
    follow the store."""
    if row.session_uri:
        try:
            return not _is_gcs_session(_cipher().decrypt(row.session_uri.encode()).decode())
        except Exception:
            pass
    return isinstance(storage.primary, S3Adapter)


def initialize_upload(actor_id, body, storage, *, origin=None, server_side=False):
    """Open an upload session; ``server_side`` sessions are filled by the server (``store_upload``), not a browser."""
    from apps.authentication.models import User
    purpose, mime, size = body.get('purpose'), body.get('contentType'), body.get('byteSize')
    if not isinstance(purpose, str) or purpose not in PURPOSES or not isinstance(mime, str):
        raise UploadError('INVALID_UPLOAD_PURPOSE_OR_TYPE')
    mime = mime.strip().lower()
    mime = {'image/jpg':'image/jpeg', 'image/pjpeg':'image/jpeg', 'image/x-png':'image/png'}.get(mime, mime)
    if not re.fullmatch(PURPOSES[purpose][1], mime):
        raise UploadError('INVALID_UPLOAD_CONTENT_TYPE')
    if type(size) is not int or size <= 0 or size > LIMITS[purpose]:
        raise UploadError('UPLOAD_TOO_LARGE_OR_EMPTY', 413)
    filename = body.get('filename', '')
    checksum = body.get('sha256') or ''
    request_key = body.get('requestKey', '')
    if (not isinstance(filename, str) or len(filename) > 255 or any(ord(c) < 32 for c in filename)
        or not isinstance(checksum, str) or (checksum and not re.fullmatch('[0-9a-f]{64}', checksum))
        or not isinstance(request_key, str) or len(request_key) > 128):
        raise UploadError('INVALID_UPLOAD_METADATA')
    if not isinstance(storage.primary, (GCSAdapter, S3Adapter, FileSystemAdapter)):
        raise UploadError('RESUMABLE_STORAGE_UNAVAILABLE', 503)
    with transaction.atomic():
        # Serializes quota and idempotency admission for this actor only.
        User.objects.select_for_update().get(id=actor_id)
        if request_key:
            existing = _session_model().objects.filter(actor_id=actor_id, request_key=request_key).first()
            if existing:
                if (existing.purpose, existing.content_type, existing.byte_size, existing.filename,
                    existing.sha256 or '') != (purpose, mime, size, filename, checksum):
                    # Once finalized the actual checksum replaces an omitted checksum.
                    if not (existing.finalized_at and not checksum and
                            (existing.purpose, existing.content_type, existing.byte_size, existing.filename)
                            == (purpose, mime, size, filename)):
                        raise UploadError('UPLOAD_IDEMPOTENCY_CONFLICT', 409)
                existing = _owned_session(actor_id, existing.id)
                return session_result(existing, storage, include_uri=True)
        active = _session_model().objects.filter(actor_id=actor_id, finalized_at__isnull=True,
                    state='uploading', expires_at__gt=timezone.now())
        if active.count() >= getattr(settings, 'VEEVEE_UPLOAD_MAX_INFLIGHT', 64):
            raise UploadError('UPLOAD_INFLIGHT_LIMIT', 429)
        if (active.aggregate(total=Sum('byte_size'))['total'] or 0)+size > getattr(
                settings, 'VEEVEE_UPLOAD_INFLIGHT_BYTES', 8*1024**3):
            raise UploadError('UPLOAD_QUOTA_EXCEEDED', 429)
        identifier = uuid4()
        browser_s3 = isinstance(storage.primary, S3Adapter) and not server_side
        lifetime = timedelta(seconds=S3Adapter.REFERENCE_UPLOAD_SECONDS) if browser_s3 else timedelta(hours=24)
        row = _session_model()(id=identifier, actor_id=actor_id,
            key=f'{PURPOSES[purpose][0]}/{actor_id}-{identifier}', purpose=purpose,
            content_type=mime, byte_size=size, filename=filename, sha256=checksum,
            request_key=request_key, expires_at=timezone.now()+lifetime, state='uploading')
        if isinstance(storage.primary, (GCSAdapter, S3Adapter)) and not server_side:
            uri = storage.primary.begin_reference_upload(row.key, mime, size, origin)
            from .storage import validate_gcs_session_uri, validate_s3_upload_uri
            if isinstance(storage.primary, S3Adapter):
                validate_s3_upload_uri(uri, storage.primary)
            else:
                validate_gcs_session_uri(uri)
            row.session_uri = _cipher().encrypt(uri.encode()).decode()
        row.save(force_insert=True)
        return session_result(row, storage, include_uri=True)


def store_upload(actor_id, body, stream, storage):
    """Upload bytes the server already holds (agent URL imports, inline data) through the same session checks.

    The session is created, written and finalized here, so size, signature and checksum checks, quotas and
    ``requestKey`` replay apply exactly as for browser uploads. Bytes that fail finalization are deleted at once.
    """
    session = initialize_upload(actor_id, body, storage, server_side=True)
    if session['state'] == 'ready':
        return session
    if session['state'] == 'verifying':
        raise UploadError('UPLOAD_VERIFYING', 503)
    storage.primary.put_stream(session['key'], stream, session['contentType'], 'private, no-store')
    try:
        return finalize_upload(actor_id, session['uploadId'], storage)
    except UploadError as error:
        if error.code != 'UPLOAD_VERIFYING':
            cancel_upload(actor_id, session['uploadId'], storage)
        raise


def upload_status(actor_id, session_id, storage):
    row = _owned_session(actor_id, session_id)
    return session_result(row, storage, include_uri=True)


def _sniff(data, mime):
    """Container signatures, not client filename/MIME, determine acceptance."""
    if mime == 'image/png': return data.startswith(b'\x89PNG\r\n\x1a\n')
    if mime == 'image/jpeg': return data.startswith(b'\xff\xd8\xff')
    if mime == 'image/gif': return data.startswith((b'GIF87a', b'GIF89a'))
    if mime == 'image/webp': return data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    if mime == 'image/tiff': return data.startswith((b'II*\x00', b'MM\x00*'))
    if mime == 'image/bmp': return data.startswith(b'BM')
    if mime in ('image/vnd.adobe.photoshop', 'image/x-photoshop'): return data.startswith(b'8BPS')
    if mime == 'application/pdf': return data.startswith(b'%PDF-')
    if mime == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document':
        return data.startswith(b'PK\x03\x04')
    if mime in ('text/plain', 'text/markdown'):  # No signature: UTF-8 without NULs (a cut trailing character is fine).
        try:
            codecs.getincrementaldecoder('utf-8')().decode(data)
        except UnicodeDecodeError:
            return False
        return bool(data) and b'\x00' not in data
    if mime == 'image/svg+xml':  # Text: the board media worker parses and sanitizes the whole document.
        return data.lstrip(b'\xef\xbb\xbf \t\r\n').startswith((b'<svg', b'<?xml', b'<!'))
    if mime in ('image/heic', 'image/heif', 'image/avif'):
        brands = data[8:128] if data[4:8] == b'ftyp' else b''
        return any(brand in brands for brand in ((b'avif', b'avis') if mime == 'image/avif'
                   else (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1')))
    if mime in ('audio/wav', 'audio/x-wav', 'audio/wave'):
        return data[:4] in (b'RIFF', b'RF64') and data[8:12] == b'WAVE'
    if mime in ('audio/ogg',): return data.startswith(b'OggS')
    if mime == 'audio/flac': return data.startswith(b'fLaC')
    if mime in ('audio/mpeg', 'audio/mp3'):
        return data.startswith(b'ID3') or len(data) > 1 and data[0] == 255 and data[1] & 224 == 224
    if mime == 'audio/aac': return len(data) > 1 and data[0] == 255 and data[1] & 246 == 240
    if mime in ('video/webm', 'audio/webm'): return data.startswith(b'\x1aE\xdf\xa3')
    if mime in ('video/mp4', 'video/quicktime', 'video/x-m4v', 'audio/mp4', 'audio/x-m4a'):
        return data[4:8] in (b'ftyp', b'wide', b'moov', b'mdat')
    return False


def _hash_object(storage, row):
    """Stream and verify the stored object; runs outside any transaction (large reads)."""
    media = storage.open(row.key)   # the primary, then a read fallback that still holds an upload begun before a switch
    digest, total, prefix = hashlib.sha256(), 0, b''
    deadline = time.monotonic()+getattr(settings, 'VEEVEE_UPLOAD_VERIFY_SECONDS', 120)
    try:
        for chunk in media.stream:
            if time.monotonic() > deadline:
                raise UploadError('UPLOAD_VERIFICATION_TIMEOUT', 503)
            total += len(chunk)
            if total > row.byte_size:
                raise UploadError('UPLOAD_SIZE_MISMATCH', 409)
            prefix = (prefix+chunk)[:128] if len(prefix) < 128 else prefix
            digest.update(chunk)
    finally:
        media.stream.close()
    if total != row.byte_size:
        raise UploadError('UPLOAD_SIZE_MISMATCH', 409)
    if not _sniff(prefix, row.content_type):
        raise UploadError('UPLOAD_SIGNATURE_MISMATCH', 422)
    if row.sha256 and row.sha256 != digest.hexdigest():
        raise UploadError('UPLOAD_CHECKSUM_MISMATCH', 422)
    return digest.hexdigest()


def _release_verifying(session_id):
    """Return a failed verification to ``uploading`` so the artist can retry; never touches other states."""
    _session_model().objects.filter(id=session_id, state='verifying', finalized_at__isnull=True).update(state='uploading')


def finalize_upload(actor_id, session_id, storage):
    # Short transaction 1: claim the row (uploading -> verifying) and run the cheap metadata checks.
    with transaction.atomic():
        row = _owned_session(actor_id, session_id, locked=True)
        if row.finalized_at:
            return session_result(row, storage)
        if row.state == 'verifying':
            raise UploadError('UPLOAD_VERIFYING', 503)
        try:
            metadata = _metadata(storage, row.key)
        except MediaNotFoundError:
            raise UploadError('UPLOAD_INCOMPLETE', 409)
        if metadata['size'] != row.byte_size:
            raise UploadError('UPLOAD_SIZE_MISMATCH', 409)
        if metadata['contentType'] != row.content_type:
            raise UploadError('UPLOAD_CONTENT_TYPE_MISMATCH', 422)
        row.state = 'verifying'
        row.save(update_fields=['state'])
    # Hashing holds no row lock and no database connection transaction.
    try:
        sha256 = _hash_object(storage, row)
    except BaseException:
        _release_verifying(row.id)
        raise
    # Short transaction 2: commit READY unless a cancel is under way or done. A cancel whose storage call failed
    # puts the session back to ``uploading``; the object it left is the one just hashed.
    with transaction.atomic():
        current = _session_model().objects.select_for_update().filter(id=row.id, actor_id=actor_id).first()
        if current is None or current.state in CANCELLED_STATES:
            raise UploadError('UPLOAD_CANCELLED', 410)
        if current.finalized_at:
            return session_result(current, storage)
        current.sha256, current.state, current.finalized_at = sha256, 'ready', timezone.now()
        current.session_uri = ''
        current.save(update_fields=['sha256', 'state', 'finalized_at', 'session_uri'])
        return session_result(current, storage)


def resolve_owned_ready_upload(actor_id, reference_id, *, purposes=None):
    """Owner-only resolution for flows that register an upload under the actor (portraits)."""
    row = _owned_session(actor_id, reference_id)
    if not row.finalized_at or row.state != 'ready':
        raise UploadError('UPLOAD_NOT_READY', 409)
    if purposes and row.purpose not in purposes:
        raise UploadError('UPLOAD_PURPOSE_MISMATCH', 403)
    return row


def resolve_ready_upload(actor_id, reference_id, *, purposes=None):
    """Resolve a READY upload for use as a reference by any authenticated actor.

    The owner path keeps its cancelled/expired errors. Mutations (finalize,
    cancel, status) still go through ``_owned_session`` and stay owner-only.
    """
    try:
        shared = _session_model().objects.filter(id=reference_id).first()
    except (ValueError, ValidationError):
        shared = None
    if shared is not None and str(shared.actor_id) != str(actor_id):
        if shared.state in CANCELLED_STATES:
            raise UploadError('UPLOAD_CANCELLED', 410)
        if not shared.finalized_at or shared.state != 'ready':
            raise UploadError('UPLOAD_NOT_READY', 409)
        if purposes and shared.purpose not in purposes:
            raise UploadError('UPLOAD_PURPOSE_MISMATCH', 403)
        return shared
    row = _owned_session(actor_id, reference_id)
    if not row.finalized_at or row.state != 'ready':
        raise UploadError('UPLOAD_NOT_READY', 409)
    if purposes and row.purpose not in purposes:
        raise UploadError('UPLOAD_PURPOSE_MISMATCH', 403)
    return row


def stream_local_chunk(actor_id, session_id, request, storage):
    if not isinstance(storage.primary, FileSystemAdapter):
        raise UploadError('LOCAL_UPLOAD_UNAVAILABLE', 404)
    row = _owned_session(actor_id, session_id)
    if row.finalized_at:
        return 200, row.byte_size
    owner = str(uuid4())
    # One writer per session. A database lease, not a row lock held across the client's upload: the request body
    # can take minutes, and no transaction may stay open that long.
    if not leases.claim(_chunk_lease(row), owner, ttl_ms=CHUNK_LEASE_MS):
        raise UploadError('UPLOAD_OFFSET_CONFLICT', 409)
    try:
        row = _owned_session(actor_id, session_id)      # a cancel may have landed before the lease was ours
        if row.finalized_at:
            return 200, row.byte_size
        return _write_local_chunk(row, request, storage)
    finally:
        leases.release(_chunk_lease(row), owner)


def _write_local_chunk(row, request, storage):
    part = _local_path(storage, row)
    part.parent.mkdir(parents=True, exist_ok=True)
    offset = part.stat().st_size if part.exists() else 0
    if not part.exists():
        try:
            if _metadata(storage, row.key)['size'] == row.byte_size:
                return 200, row.byte_size
        except MediaNotFoundError:
            pass
    value = request.headers.get('Content-Range', '')
    if value == f'bytes */{row.byte_size}':
        if offset == row.byte_size:
            with part.open('rb') as stream:
                storage.primary.put_stream(row.key, stream, row.content_type, 'private, no-store')
            return 200, offset
        return 308, offset
    match = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+)', value)
    if not match:
        raise UploadError('INVALID_CONTENT_RANGE')
    start, end, size = map(int, match.groups())
    length = end-start+1
    if size != row.byte_size or start != offset or end >= size or length <= 0:
        raise UploadError('UPLOAD_OFFSET_CONFLICT', 409)
    if length > CHUNK_BYTES or (end+1 < size and length % (256*1024)):
        raise UploadError('INVALID_CHUNK_SIZE', 413)
    if request.headers.get('Content-Type') != row.content_type:
        raise UploadError('UPLOAD_CONTENT_TYPE_MISMATCH')
    try:
        if int(request.headers.get('Content-Length', '0')) != length:
            raise UploadError('UPLOAD_CHUNK_LENGTH_MISMATCH')
    except ValueError:
        raise UploadError('INVALID_CONTENT_LENGTH')
    with part.open('ab') as output:
        count = 0
        deadline = time.monotonic()+120
        try:
            while chunk := request.read(min(256*1024, length-count+1)):
                if time.monotonic() > deadline:
                    raise UploadError('UPLOAD_CHUNK_TIMEOUT', 408)
                count += len(chunk)
                if count > length:
                    raise UploadError('UPLOAD_CHUNK_LENGTH_MISMATCH')
                output.write(chunk)
            if count != length:
                raise UploadError('UPLOAD_CHUNK_LENGTH_MISMATCH')
        except Exception:
            output.truncate(offset)
            raise
    offset += count
    if offset == size:
        with part.open('rb') as stream:
            storage.primary.put_stream(row.key, stream, row.content_type, 'private, no-store')
        part.unlink(missing_ok=True)
        return 200, offset
    return 308, offset


def cancel_upload(actor_id, session_id, storage):
    """Cancel in three steps so no transaction spans a storage call, as ``finalize_upload`` does for its reads.

    The row is first marked ``cancelling`` under its lock, which makes a concurrent finalize or chunk refuse; the
    staged object is then deleted with no transaction open; the row ends ``cancelled``. A crash in between leaves
    ``cancelling``, which a retry and the expiry sweep both resume; a storage failure puts the session back to
    ``uploading``, never ``verifying``: the finalize that held that claim may already have given up."""
    with transaction.atomic():
        row = _session_model().objects.select_for_update().filter(id=session_id, actor_id=actor_id).first()
        if not row:
            raise UploadError('UPLOAD_NOT_FOUND', 404)
        if row.finalized_at:
            raise UploadError('UPLOAD_ALREADY_READY', 409)
        if row.state == 'cancelled':
            return {'version': 1, 'uploadId': str(row.id), 'state': 'cancelled'}
        if row.state != 'cancelling':
            row.state = 'cancelling'
            row.save(update_fields=['state'])
    owner = str(uuid4())
    local = isinstance(storage.primary, FileSystemAdapter)
    try:
        # A chunk still being written would recreate the part file; it keeps the lease until it is done.
        if local and not leases.claim(_chunk_lease(row), owner, ttl_ms=CHUNK_LEASE_MS):
            raise UploadError('UPLOAD_CANCEL_UNAVAILABLE', 503)
        if isinstance(storage.primary, GCSAdapter) and row.session_uri:
            import requests
            from cryptography.fernet import InvalidToken
            from .storage import validate_gcs_session_uri
            try:
                uri = _cipher().decrypt(row.session_uri.encode()).decode()
            except InvalidToken:
                # Sealed under a key that is gone: the GCS session cannot be cancelled and expires on its own,
                # so settle the row rather than retry it forever. The staged object is still deleted below.
                uri = None
                logger.warning('Upload session %s has an undecryptable session URI; cancelling without it', row.id)
            if uri and not _is_gcs_session(uri):
                # A presigned S3 PUT (begun before the store moved back to GCS) has no session to cancel and cannot be
                # revoked; it expires with its hour. Only the staged object is deleted below.
                uri = None
            if uri:
                validate_gcs_session_uri(uri)
                response = requests.delete(uri, timeout=15, allow_redirects=False)
                # GCS uses 499 for successful cancellation; 404/410 are already gone.
                if response.status_code not in (200, 204, 404, 410, 499):
                    raise UploadError('UPLOAD_CANCEL_UNAVAILABLE', 503)
        if local:
            _local_path(storage, row).unlink(missing_ok=True)
        # Only this new, unpublished, actor-owned staging object can be deleted.
        storage.primary.delete(row.key)
    except BaseException:
        # A cancel that could not finish leaves the session usable, as it always has; only a crash stays ``cancelling``.
        _session_model().objects.filter(id=row.id, state='cancelling').update(state='uploading')
        raise
    finally:
        if local:
            leases.release(_chunk_lease(row), owner)
    _session_model().objects.filter(id=row.id, finalized_at__isnull=True).update(state='cancelled', session_uri='')
    return {'version': 1, 'uploadId': str(row.id), 'state': 'cancelled'}


def cleanup_expired_uploads(storage, *, limit=100):
    """Bounded orphan collector; READY rows and legacy/catalog objects are excluded.

    A row that cannot be cancelled is logged and pushed an hour out so the next sweep moves past it;
    returns ``{'cleaned': n, 'failed': m}``.
    """
    cleaned = failed = 0
    candidates = list(_session_model().objects.filter(state__in=('uploading', 'verifying', 'cancelling'),
        finalized_at__isnull=True, expires_at__lte=timezone.now()).order_by('expires_at', 'id').values_list('id', 'actor_id')[:limit])
    for identifier, actor_id in candidates:
        try:
            cancel_upload(actor_id, identifier, storage)
            cleaned += 1
        except Exception:
            failed += 1
            logger.exception('Expired upload cleanup failed for %s', identifier)
            _session_model().objects.filter(id=identifier, state__in=('uploading', 'verifying', 'cancelling')).update(expires_at=timezone.now() + timedelta(hours=1))
    return {'cleaned': cleaned, 'failed': failed}
