"""Copy media that lives only in the S3 bucket into the GCS bucket, under the name GCS-primary reads will use.

Object names are identical in both stores (``PrefixedStorage``: every write goes under the media prefix), so the copy
is name-for-name and no database row changes. The copy is additive and safe to repeat:

* S3 is only listed, inspected and read; nothing is ever written to or deleted from it.
* GCS gets create-only writes (``if_generation_match=0``): an object that exists is never replaced, and nothing is
  deleted. An existing object whose bytes differ from S3's is reported as a conflict and left alone.
* Every copied object is verified against the bytes read from S3 (size, MD5 and CRC32C); the manifest records size,
  MD5, SHA-256, CRC32C and the GCS generation for each.
* A run that stops half way is resumed by running it again: finished objects are found identical and skipped.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
import tempfile
import threading
from urllib.parse import unquote

from .keys import InvalidMediaKey, media_key_from_ref, validate_key

CHUNK = 1024 * 1024
UPLOAD_CHUNK = 16 * 1024 * 1024        # resumable GCS upload chunk (a multiple of 256 KiB)
PLAIN_ETAG = re.compile(r'[0-9a-f]{32}')

COPIED, WOULD_COPY, IDENTICAL, CONFLICT, FAILED = 'copied', 'would_copy', 'exists_identical', 'conflict', 'failed'
COVERED, MISSING_EVERYWHERE = 'covered_in_gcs', 'missing_in_both'


def _crc32c():
    import google_crc32c
    return google_crc32c.Checksum()


class Digests:
    """MD5, SHA-256 and CRC32C of a byte stream, in the encodings GCS reports (MD5 and CRC32C base64)."""
    def __init__(self):
        self.md5, self.sha256, self.crc, self.size = hashlib.md5(), hashlib.sha256(), _crc32c(), 0

    def update(self, chunk):
        self.md5.update(chunk)
        self.sha256.update(chunk)
        self.crc.update(chunk)
        self.size += len(chunk)

    @property
    def md5_b64(self):
        return base64.b64encode(self.md5.digest()).decode()

    @property
    def crc32c_b64(self):
        return base64.b64encode(self.crc.digest()).decode()


def _is_missing(error):
    code = getattr(error, 'code', None)
    response = getattr(error, 'response', {}) or {}
    return code in (404, '404') or response.get('Error', {}).get('Code') in ('404', 'NoSuchKey', 'NotFound')


class Copier:
    """One copy run. ``s3`` is a boto3 S3 client, ``gcs_bucket`` a ``google.cloud.storage.Bucket``; ``manifest`` is an
    open text file that receives one JSON line per object; ``execute`` False inspects and counts without writing."""

    def __init__(self, s3, s3_bucket, gcs_bucket, *, prefix, manifest=None, execute=False, workers=4,
                 timeout=300, tempdir=None):
        self.s3, self.s3_bucket, self.gcs, self.prefix = s3, s3_bucket, gcs_bucket, prefix
        self.manifest, self.execute, self.workers, self.timeout, self.tempdir = manifest, execute, workers, timeout, tempdir
        self.lock = threading.Lock()
        self.records = []
        self.totals = {}

    # -- sources -----------------------------------------------------------------------------------------------

    def list_objects(self, *, since=None, limit=None):
        """Every S3 object under the media prefix (optionally only those modified at or after ``since``)."""
        seen = 0
        for page in self.s3.get_paginator('list_objects_v2').paginate(Bucket=self.s3_bucket, Prefix=self.prefix):
            for item in page.get('Contents', []):
                if item['Key'].endswith('/') or (since and item['LastModified'] < since):
                    continue
                yield {'key': item['Key'], 'size': int(item['Size']), 'etag': item.get('ETag', '').strip('"'),
                       'last_modified': item['LastModified']}
                seen += 1
                if limit and seen >= limit:
                    return

    def head(self, key):
        try:
            item = self.s3.head_object(Bucket=self.s3_bucket, Key=key)
        except Exception as error:
            if _is_missing(error):
                return None
            raise
        return {'key': key, 'size': int(item['ContentLength']), 'etag': item.get('ETag', '').strip('"'),
                'last_modified': item.get('LastModified')}

    def read_names(self, key):
        """The object names a GCS-primary read tries for the logical ``key`` (``PrefixedStorage.open`` order)."""
        prefixed = self.prefix + key
        return (prefixed, key) if key.startswith('thumbs/') else (key, prefixed)

    # -- one object --------------------------------------------------------------------------------------------

    def _s3_digests(self, item):
        """Stream the S3 object into a temporary file, hashing it; the file is retry-safe for the upload."""
        spool = tempfile.TemporaryFile(dir=self.tempdir)
        try:
            options = {'Bucket': self.s3_bucket, 'Key': item['key']}
            if item.get('etag'):
                options['IfMatch'] = item['etag']
            result = self.s3.get_object(**options)
            digests, body = Digests(), result['Body']
            try:
                while True:
                    chunk = body.read(CHUNK)
                    if not chunk:
                        break
                    digests.update(chunk)
                    spool.write(chunk)
            finally:
                body.close()
            if digests.size != item['size']:
                raise IOError(f"S3 returned {digests.size} bytes, expected {item['size']}")
            spool.seek(0)
            return spool, digests, result
        except BaseException:
            spool.close()
            raise

    def _same_bytes(self, blob, item, digests=None):
        """True when the existing GCS object holds exactly S3's bytes (size, then MD5; hashing S3 only when its ETag
        is not a plain MD5, as with multipart or KMS-encrypted objects)."""
        if int(blob.size or 0) != item['size']:
            return False
        if digests is None and PLAIN_ETAG.fullmatch(item.get('etag') or ''):
            if base64.b64encode(bytes.fromhex(item['etag'])).decode() == blob.md5_hash:
                return True
        if digests is None:
            spool, digests, _ = self._s3_digests(item)
            spool.close()
        return digests.md5_b64 == blob.md5_hash

    def copy_object(self, item):
        """Copy one object; returns its manifest record. Never raises for a per-object problem."""
        key = item['key']
        record = {'key': key, 'size': item['size'], 's3_etag': item.get('etag'),
                  's3_last_modified': item['last_modified'].isoformat() if item.get('last_modified') else None}
        try:
            blob = self.gcs.get_blob(key, timeout=self.timeout)
            if blob is not None:
                return self._existing(record, blob, item)
            if not self.execute:
                record['status'] = WOULD_COPY
                return record
            spool, digests, source = self._s3_digests(item)
            try:
                record.update(md5=digests.md5_b64, sha256=digests.sha256.hexdigest(), crc32c=digests.crc32c_b64)
                target = self.gcs.blob(key, chunk_size=UPLOAD_CHUNK)
                content_type = source.get('ContentType') or 'application/octet-stream'
                for attribute, field in (('cache_control', 'CacheControl'), ('content_disposition', 'ContentDisposition'),
                                         ('content_language', 'ContentLanguage')):
                    if source.get(field):
                        setattr(target, attribute, source[field])
                if source.get('Metadata'):
                    target.metadata = dict(source['Metadata'])
                try:
                    target.upload_from_file(spool, size=item['size'], content_type=content_type, checksum='crc32c',
                                            if_generation_match=0, timeout=self.timeout)
                except Exception as error:
                    if type(error).__name__ != 'PreconditionFailed' and getattr(error, 'code', None) != 412:
                        raise
                    # Another writer created it first; whatever is there is judged exactly like any existing object.
                    return self._existing(record, self.gcs.get_blob(key, timeout=self.timeout), item, digests)
            finally:
                spool.close()
            stored = self.gcs.get_blob(key, timeout=self.timeout)
            if stored is None or int(stored.size or 0) != digests.size or stored.md5_hash != digests.md5_b64 \
                    or stored.crc32c != digests.crc32c_b64:
                record.update(status=FAILED, error='GCS object does not match the bytes read from S3 after upload')
                return record
            record.update(status=COPIED, gcs_generation=stored.generation)
            return record
        except Exception as error:
            record.update(status=FAILED, error=f'{type(error).__name__}: {str(error)[:300]}')
            return record

    def _existing(self, record, blob, item, digests=None):
        if blob is None:
            raise IOError('object vanished between the existence check and the create')
        if self._same_bytes(blob, item, digests):
            record.update(status=IDENTICAL, gcs_generation=blob.generation, md5=blob.md5_hash)
        else:
            record.update(status=CONFLICT, gcs_size=int(blob.size or 0), gcs_md5=blob.md5_hash,
                          error='GCS already holds different bytes under this name; left untouched')
        return record

    # -- runs --------------------------------------------------------------------------------------------------

    def _note(self, record):
        with self.lock:
            self.records.append(record)
            bucket = self.totals.setdefault(record['status'], {'objects': 0, 'bytes': 0})
            bucket['objects'] += 1
            bucket['bytes'] += record.get('size') or 0
            if self.manifest:
                self.manifest.write(json.dumps(record, sort_keys=True) + '\n')
                self.manifest.flush()
        return record

    def run(self, items):
        """Copy every item (a dict from ``list_objects``/``head``), ``workers`` at a time."""
        with ThreadPoolExecutor(max_workers=max(1, self.workers)) as pool:
            for record in pool.map(lambda item: self._note(self.copy_object(item)), items):
                yield record

    # -- database references -----------------------------------------------------------------------------------

    def reconcile_key(self, key):
        """For a key a database row refers to: is it readable from GCS already, and if not, copy it from S3 (from
        wherever a read would have found it there)."""
        names = self.read_names(key)
        for name in names:
            if self.gcs.get_blob(name, timeout=self.timeout) is not None:
                return self._note({'key': name, 'status': COVERED, 'size': 0, 'referenced_as': key})
        for name in names:
            item = self.head(name)
            if item:
                record = self.copy_object(item)
                record['referenced_as'] = key
                return self._note(record)
        return self._note({'key': key, 'status': MISSING_EVERYWHERE, 'size': 0})

    def summary(self):
        return {'executed': self.execute, 'prefix': self.prefix, 'totals': self.totals,
                'objects': sum(v['objects'] for v in self.totals.values()),
                'bytes': sum(v['bytes'] for v in self.totals.values())}


def json_media_keys(value, cdn_url=''):
    """Every storage key found in the strings of a JSON document."""
    keys, stack = set(), [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            key = media_key_from_ref(item, cdn_url)
            if key:
                keys.add(key)
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return keys


def referenced_keys(since_ms, cdn_url=''):
    """The storage keys that rows created (or, for boards, updated) at or after ``since_ms`` refer to. Rows hold
    logical keys or ``/api/media/<key>`` paths, never a bucket or signed URL, so they are the same under either store."""
    from datetime import datetime, timezone
    from apps.assets.models import Asset, ManagedPortraitAsset, PortraitAsset
    from apps.authentication.models import User
    from apps.canvas.models import BoardMedia, CanvasBoard
    from apps.exports.models import MediaExport
    from apps.generation.models import Generation
    from .models import UploadSession
    keys = set()

    def add(value):
        key = media_key_from_ref(value, cdn_url) if isinstance(value, str) else None
        if key:
            keys.add(key)

    def add_json(value):
        keys.update(json_media_keys(value, cdn_url))

    since = datetime.fromtimestamp(since_ms / 1000, timezone.utc)
    for row in Generation.objects.filter(created_at__gte=since_ms).values_list(
            'url', 'poster', 'continuation_frame_url', 'last_frame_url', 'layers', 'reference_images',
            'reference_videos', 'reference_audios').iterator():
        for value in row[:4]:
            add(value)
        for value in row[4:]:
            add_json(value)
    for value in PortraitAsset.objects.filter(created_at__gte=since_ms).values_list('image_url', flat=True).iterator():
        add(value)
    for source, registered in ManagedPortraitAsset.objects.filter(created_at__gte=since_ms).values_list(
            'source_key', 'registered_key').iterator():
        add(source), add(registered)
    for value in Asset.objects.filter(created_at__gte=since_ms).values_list('images', flat=True).iterator():
        add_json(value)
    for value in User.objects.filter(created_at__gte=since_ms).values_list('avatar_url', flat=True).iterator():
        add(value)
    for value in MediaExport.objects.filter(created_at__gte=since_ms).values_list('output_key', flat=True).iterator():
        if value:
            keys.add(value)
    for source, key in BoardMedia.objects.filter(created_at__gte=since_ms).values_list('source_key', 'key').iterator():
        add(source), add(key)
    for value in CanvasBoard.objects.filter(updated_at__gte=since_ms).values_list('data', flat=True).iterator():
        add_json(value)
    for value in UploadSession.objects.filter(created_at__gte=since).values_list('key', flat=True).iterator():
        keys.add(value)
    return sorted(keys)


def parse_key_line(line):
    """A key-file line: a logical key, or a ``/api/media/<key>`` path; blank lines and ``#`` comments are ignored."""
    line = line.strip()
    if not line or line.startswith('#'):
        return None
    key = media_key_from_ref(line)
    if key:
        return key
    try:
        return validate_key(unquote(line))
    except InvalidMediaKey:
        return None
