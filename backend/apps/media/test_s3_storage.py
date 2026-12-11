"""S3 as the media store while GCS is unavailable: prefixed writes, legacy reads, presigned single-PUT uploads."""
import io
import os
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from botocore.exceptions import ClientError
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from apps.authentication.models import User
from .models import UploadSession
from .storage import (MediaNotFoundError, PrefixedS3Adapter, ReadOnlyPrefixedS3Adapter, S3Adapter, StorageService, _s3_client, configured_storage,
                      validate_s3_upload_uri)
from .uploads import UploadError, cancel_upload, finalize_upload, initialize_upload, upload_status

PREFIX = 'private-namespace-0001/'
BUCKET = 'ais-film-platform-media'
PNG = b'\x89PNG\r\n\x1a\n' + b'fixture'
FIXTURE_KEYS = {'AWS_ACCESS_KEY_ID': 'AKIAFIXTURE', 'AWS_SECRET_ACCESS_KEY': 'fixture-secret'}


def client_error(code, operation):
    return ClientError({'Error': {'Code': code}}, operation)


class FakeS3:
    """The S3 calls the adapter makes, over a dict; presigning uses a real offline boto3 client."""
    def __init__(self):
        self.objects = {}
        with patch.dict(os.environ, FIXTURE_KEYS):
            self.presigner = _s3_client('us-east-1')

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise client_error('404', 'HeadObject')
        data, content_type = self.objects[Key]
        return {'ContentLength': len(data), 'ContentType': content_type, 'ETag': '"e"'}

    def get_object(self, Bucket, Key, Range=None, IfMatch=None):
        data, content_type = self.objects[Key]
        return {'Body': io.BytesIO(data), 'ContentType': content_type}

    def put_object(self, Bucket, Key, Body, ContentType, CacheControl, IfNoneMatch=None):
        if IfNoneMatch == '*' and Key in self.objects:
            raise client_error('PreconditionFailed', 'PutObject')
        self.objects[Key] = (bytes(Body), ContentType)

    def upload_fileobj(self, stream, bucket, key, ExtraArgs):
        self.objects[key] = (stream.read(), ExtraArgs['ContentType'])

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def generate_presigned_url(self, *args, **kwargs):
        with patch.dict(os.environ, FIXTURE_KEYS):
            return self.presigner.generate_presigned_url(*args, **kwargs)


class PrefixedS3AdapterTests(SimpleTestCase):
    def setUp(self):
        self.client = FakeS3()
        self.adapter = PrefixedS3Adapter(self.client, BUCKET, prefix=PREFIX)

    def test_writes_only_under_the_prefix_and_never_replace_the_bucket_s_older_objects(self):
        self.client.objects['generations/old.png'] = (b'pre-gcs', 'image/png')
        self.client.objects['thumbs/512/generations/old.png.webp'] = (b'old-thumb', 'image/webp')
        storage = StorageService(self.adapter)
        storage.upload_buffer(PNG, 'generations/new.png', 'png')
        self.assertTrue(self.adapter.put_create_only('thumbs/512/generations/old.png.webp', b'new', 'image/webp', 'c'))
        self.assertFalse(self.adapter.put_create_only('thumbs/512/generations/old.png.webp', b'again', 'image/webp', 'c'))
        self.adapter.delete('generations/old.png')
        self.assertEqual(self.client.objects['generations/old.png'], (b'pre-gcs', 'image/png'))
        self.assertEqual(self.client.objects['thumbs/512/generations/old.png.webp'], (b'old-thumb', 'image/webp'))
        self.assertEqual(self.client.objects[PREFIX + 'generations/new.png'], (PNG, 'image/png'))
        self.assertEqual(self.client.objects[PREFIX + 'thumbs/512/generations/old.png.webp'][0], b'new')
        self.assertFalse(any(key not in ('generations/old.png', 'thumbs/512/generations/old.png.webp') and not key.startswith(PREFIX)
                             for key in self.client.objects))

    def test_reads_serve_pre_gcs_objects_by_their_canonical_key_and_new_objects_by_prefix(self):
        self.client.objects['generations/old.png'] = (b'pre-gcs', 'image/png')
        self.client.objects[PREFIX + 'generations/new.png'] = (b'outage', 'image/png')
        storage = StorageService(self.adapter)
        self.assertEqual(storage.read('generations/old.png'), b'pre-gcs')
        self.assertEqual(storage.read('generations/new.png'), b'outage')
        with self.assertRaises(MediaNotFoundError):
            storage.read('generations/gcs-only.png')
        with self.assertRaises(MediaNotFoundError):
            self.adapter.upload_metadata('uploads/missing')
        url = urlsplit(storage.browser_url('generations/new.png'))
        self.assertEqual((url.scheme, url.hostname, url.path), ('https', BUCKET + '.s3.amazonaws.com', '/' + PREFIX + 'generations/new.png'))
        self.assertEqual(parse_qs(url.query)['X-Amz-Algorithm'], ['AWS4-HMAC-SHA256'])
        self.assertEqual(urlsplit(storage.signed_read_url('generations/old.png')).path, '/generations/old.png')

    def test_presigned_reference_uploads_are_bound_to_this_bucket(self):
        url = self.adapter.begin_reference_upload('uploads/image-reference/a-b', 'image/png', len(PNG))
        self.assertEqual(validate_s3_upload_uri(url, self.adapter), url)
        parsed = urlsplit(url)
        self.assertEqual(parsed.path, '/' + PREFIX + 'uploads/image-reference/a-b')
        query = parse_qs(parsed.query)
        self.assertEqual(query['X-Amz-Expires'], ['3600'])
        signed = query['X-Amz-SignedHeaders'][0].split(';')
        self.assertIn('content-type', signed)
        self.assertIn('if-none-match', signed, 'create-only: the URL cannot overwrite a verified object')
        self.assertIn('content-length', signed)
        for unsafe in (url.replace('https://', 'http://'), url.replace(BUCKET, 'other-bucket'),
                       url.replace('.amazonaws.com', '.amazonaws.com:444'), 'https://storage.googleapis.com/upload?id=x'):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                validate_s3_upload_uri(unsafe, self.adapter)


    def test_presigned_reference_uploads_accept_only_the_declared_byte_size(self):
        def presign(size):
            return self.client.generate_presigned_url('put_object', Params={'Bucket':BUCKET,
                'Key':PREFIX + 'uploads/image-reference/a-b', 'ContentType':'image/png', 'ContentLength':size,
                'IfNoneMatch':'*'}, ExpiresIn=S3Adapter.REFERENCE_UPLOAD_SECONDS)
        with patch('botocore.auth.get_current_datetime', return_value=datetime(2026, 12, 9, 12)):
            url = self.adapter.begin_reference_upload('uploads/image-reference/a-b', 'image/png', len(PNG))
            self.assertEqual(url, presign(len(PNG)))
            self.assertNotEqual(parse_qs(urlsplit(url).query)['X-Amz-Signature'],
                                parse_qs(urlsplit(presign(len(PNG) + 1)).query)['X-Amz-Signature'])


class ConfiguredS3StorageTests(SimpleTestCase):
    def test_the_s3_backend_is_prefixed_like_gcs(self):
        with patch.dict(os.environ, FIXTURE_KEYS), override_settings(VEEVEE_MEDIA_CONFIG={
                'backend': 's3', 'bucket': BUCKET, 'prefix': PREFIX, 'region': 'us-east-1'}):
            storage = configured_storage()
        self.assertIsInstance(storage.primary, PrefixedS3Adapter)
        self.assertEqual((storage.primary.bucket, storage.primary.prefix, storage.fallback), (BUCKET, PREFIX, None))
        with override_settings(VEEVEE_MEDIA_CONFIG={'backend': 's3', 'bucket': BUCKET, 'prefix': '', 'region': 'us-east-1'}):
            self.assertIs(type(configured_storage().primary), S3Adapter)

    def test_the_gcs_read_fallback_reads_s3_objects_by_the_same_prefixed_names(self):
        with patch('google.cloud.storage.Client'), override_settings(VEEVEE_MEDIA_CONFIG={
                'backend': 'gcs', 'bucket': 'aistudio-media-bucket', 'prefix': PREFIX, 'legacy_s3_bucket': BUCKET,
                'legacy_s3_region': 'us-east-1'}):
            storage = configured_storage()
        self.assertIsInstance(storage.fallback, ReadOnlyPrefixedS3Adapter)
        self.assertEqual((storage.fallback.bucket, storage.fallback.prefix), (BUCKET, PREFIX))


class S3ReferenceUploadTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create(id=uuid4(), email='s3-upload@example.test', name='Uploader',
            role='user', password_hash='x', password_salt='', created_at=1)
        self.client = FakeS3()
        self.storage = StorageService(PrefixedS3Adapter(self.client, BUCKET, prefix=PREFIX))

    def body(self, **kwargs):
        return {'purpose': 'image-reference', 'contentType': 'image/png', 'byteSize': len(PNG), 'filename': 'image.png',
                'requestKey': str(uuid4()), **kwargs}

    def test_a_browser_upload_is_one_presigned_put_then_the_usual_finalize(self):
        session = initialize_upload(self.user.id, self.body(), self.storage, origin='https://veevee.ai')
        self.assertEqual((session['uploadProtocol'], session['chunkBytes'], session['state']), ('single-put', len(PNG), 'uploading'))
        target = urlsplit(session['uploadUrl'])
        self.assertEqual((target.hostname, target.path), (BUCKET + '.s3.amazonaws.com', '/' + PREFIX + session['key']))
        row = UploadSession.objects.get(id=session['uploadId'])
        self.assertNotIn('X-Amz-Signature', row.session_uri, 'the bearer URL is stored encrypted')
        self.assertLessEqual(row.expires_at - timezone.now(), timedelta(hours=1), 'the session ends with its URL')
        self.assertGreater(row.expires_at - timezone.now(), timedelta(minutes=59))
        self.assertEqual(upload_status(self.user.id, row.id, self.storage)['uploadUrl'], session['uploadUrl'])
        with self.assertRaises(UploadError) as incomplete:
            finalize_upload(self.user.id, session['uploadId'], self.storage)
        self.assertEqual(incomplete.exception.code, 'UPLOAD_INCOMPLETE')
        self.client.objects[PREFIX + session['key']] = (PNG, 'image/png')     # the browser's PUT
        ready = finalize_upload(self.user.id, session['uploadId'], self.storage)
        self.assertEqual((ready['state'], ready['ref']), ('ready', '/api/media/' + session['key']))
        self.assertNotIn('uploadProtocol', ready)
        self.assertEqual(self.storage.read(session['key']), PNG)

    def test_cancel_deletes_the_staged_object_and_server_side_sessions_have_no_url(self):
        session = initialize_upload(self.user.id, self.body(), self.storage)
        self.client.objects[PREFIX + session['key']] = (PNG, 'image/png')
        self.assertEqual(cancel_upload(self.user.id, session['uploadId'], self.storage)['state'], 'cancelled')
        self.assertNotIn(PREFIX + session['key'], self.client.objects)
        server = initialize_upload(self.user.id, self.body(), self.storage, server_side=True)
        self.assertNotIn('uploadUrl', server)
        self.assertGreater(UploadSession.objects.get(id=server['uploadId']).expires_at - timezone.now(), timedelta(hours=23))


class PortraitRegistrationHostTests(SimpleTestCase):
    def test_byteplus_may_fetch_portraits_from_the_configured_s3_bucket_only(self):
        from apps.assets.portrait_registration import signed_by_storage
        s3 = StorageService(PrefixedS3Adapter(FakeS3(), BUCKET, prefix=PREFIX))
        with patch('apps.media.storage.get_storage', return_value=s3):
            self.assertTrue(signed_by_storage('storage.googleapis.com'))
            self.assertTrue(signed_by_storage(BUCKET + '.s3.amazonaws.com'))
            self.assertTrue(signed_by_storage(BUCKET + '.s3.us-east-1.amazonaws.com'))
            self.assertFalse(signed_by_storage('other-bucket.s3.amazonaws.com'))
            self.assertFalse(signed_by_storage('attacker.example'))
        gcs_with_fallback = StorageService(object(), PrefixedS3Adapter(FakeS3(), BUCKET, prefix=PREFIX))
        with patch('apps.media.storage.get_storage', return_value=gcs_with_fallback):
            self.assertTrue(signed_by_storage(BUCKET + '.s3.amazonaws.com'))
