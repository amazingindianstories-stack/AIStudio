"""Moving back from S3 to GCS: the fail-fast read-only S3 fallback, upload sessions that cross the switch, and the
create-only verified copy of S3-era objects into GCS."""
import base64
import hashlib
import io
import json
import os
import tempfile
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch
from uuid import uuid4
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from apps.authentication.models import User
from . import s3_to_gcs
from .models import UploadSession
from .storage import (FailFast, GCSAdapter, InvalidMediaRangeError, MediaNotFoundError, MediaUnavailableError, PrefixedS3Adapter,
                      ReadOnlyPrefixedS3Adapter, ReadOnlyS3Adapter, StorageService, configured_storage)
from .test_s3_storage import BUCKET, FIXTURE_KEYS, PNG, PREFIX, FakeS3, client_error
from .uploads import UploadError, cancel_upload, finalize_upload, initialize_upload, upload_status


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class FailFastTests(SimpleTestCase):
    def test_a_failure_pauses_reads_then_they_resume_and_a_missing_object_never_pauses(self):
        clock, calls = Clock(), []
        breaker = FailFast(30, clock)

        def broken():
            calls.append('broken')
            raise TimeoutError('slow')

        def missing():
            raise MediaNotFoundError('k')
        with self.assertRaises(MediaNotFoundError):
            breaker.call(missing)
        with self.assertRaises(TimeoutError):
            breaker.call(broken)
        with self.assertRaises(MediaUnavailableError):
            breaker.call(broken)
        self.assertEqual(calls, ['broken'], 'the paused store is not asked again')
        clock.now += 31
        self.assertEqual(breaker.call(lambda: 'ok'), 'ok')

    def test_the_unavailable_error_is_an_oserror_so_read_paths_treat_it_as_a_storage_failure(self):
        self.assertTrue(issubclass(MediaUnavailableError, OSError))


class ReadOnlyS3AdapterTests(SimpleTestCase):
    def setUp(self):
        self.client = FakeS3()
        self.clock = Clock()
        self.adapter = ReadOnlyPrefixedS3Adapter(self.client, BUCKET, prefix=PREFIX, breaker=FailFast(30, self.clock))

    def test_it_reads_s3_era_and_older_objects_by_the_same_names(self):
        self.client.objects['generations/old.png'] = (b'pre-gcs', 'image/png')
        self.client.objects[PREFIX + 'generations/new.png'] = (PNG, 'image/png')
        storage = StorageService(self.adapter)
        self.assertEqual((storage.read('generations/old.png'), storage.read('generations/new.png')), (b'pre-gcs', PNG))
        self.assertEqual(self.adapter.upload_metadata('generations/new.png')['size'], len(PNG))
        with self.assertRaises(MediaNotFoundError):
            storage.read('generations/none.png')

    def test_every_write_path_is_refused_before_any_request(self):
        before = dict(self.client.objects)
        for name, args in (('put', ('a', b'x', 'image/png', 'c')), ('put_create_only', ('a', b'x', 'image/png', 'c')),
                           ('put_stream', ('a', io.BytesIO(b'x'), 'image/png', 'c')), ('delete', ('a',)),
                           ('signed_upload_url', ('a', 'image/png')), ('create_resumable_upload_session', ('a',)),
                           ('begin_reference_upload', ('a', 'image/png', 1))):
            with self.subTest(name), self.assertRaises(PermissionError):
                getattr(self.adapter, name)(*args)
        self.assertEqual(self.client.objects, before)
        plain = ReadOnlyS3Adapter(self.client, BUCKET)
        with self.assertRaises(PermissionError):
            plain.delete('generations/old.png')

    def test_an_unreachable_bucket_fails_fast_instead_of_stalling_each_miss(self):
        class Down(FakeS3):
            asked = 0

            def get_object(self, **kwargs):
                Down.asked += 1
                raise client_error('InternalError', 'GetObject')

            def head_object(self, **kwargs):
                Down.asked += 1
                raise client_error('InternalError', 'HeadObject')
        adapter = ReadOnlyPrefixedS3Adapter(Down(), BUCKET, prefix=PREFIX, breaker=FailFast(30, self.clock))
        with self.assertRaises(Exception) as first:
            adapter.open('generations/a.png')
        self.assertNotIsInstance(first.exception, MediaUnavailableError)
        asked = Down.asked
        with self.assertRaises(MediaUnavailableError):
            adapter.open('generations/b.png')
        with self.assertRaises(MediaUnavailableError):
            adapter.exists('generations/b.png')
        self.assertEqual(Down.asked, asked)

    def test_an_unsatisfiable_range_on_an_s3_only_object_does_not_pause_the_fallback(self):
        class MissingPrimary:
            def open(self, key, range_header=None):
                raise MediaNotFoundError(key)
        self.client.objects[PREFIX + 'generations/s3-only.png'] = (PNG, 'image/png')
        self.client.objects[PREFIX + 'generations/empty.png'] = (b'', 'image/png')
        storage = StorageService(MissingPrimary(), self.adapter)
        for key, range_header in (('generations/s3-only.png', 'bytes=999999999999-'),
                                  ('generations/empty.png', 'bytes=0-')):
            with self.subTest(key), self.assertRaises(InvalidMediaRangeError):
                storage.open(key, range_header)
        self.assertEqual(storage.read('generations/s3-only.png'), PNG)
        media = storage.open('generations/s3-only.png', 'bytes=0-3')
        self.assertEqual((media.status, b''.join(media.stream)), (206, PNG[:4]))

    def test_the_configured_fallback_is_read_only_with_short_timeouts(self):
        for config, expected in (({'prefix': PREFIX}, ReadOnlyPrefixedS3Adapter), ({'prefix': ''}, ReadOnlyS3Adapter)):
            with self.subTest(config), patch('google.cloud.storage.Client'), patch.dict(os.environ, FIXTURE_KEYS), \
                    override_settings(VEEVEE_MEDIA_CONFIG={'backend': 'gcs', 'bucket': 'aistudio-media-bucket',
                        'legacy_s3_bucket': BUCKET, 'legacy_s3_region': 'us-east-1', **config}):
                storage = configured_storage()
            self.assertIs(type(storage.fallback), expected)
            options = storage.fallback.client.meta.config
            self.assertEqual((options.connect_timeout, options.read_timeout), (3, 8))
            self.assertEqual(options.retries["total_max_attempts"], 2)
        self.assertNotIsInstance(storage.fallback, PrefixedS3Adapter)

    def test_the_s3_primary_keeps_its_ordinary_timeouts(self):
        with patch.dict(os.environ, FIXTURE_KEYS), override_settings(VEEVEE_MEDIA_CONFIG={
                'backend': 's3', 'bucket': BUCKET, 'prefix': PREFIX, 'region': 'us-east-1'}):
            options = configured_storage().primary.client.meta.config
        self.assertEqual((options.connect_timeout, options.read_timeout), (15, 15))


class FakeGCS(GCSAdapter):
    """A GCS primary over a dict: native resumable sessions, create-only writes, metadata."""
    def __init__(self):
        self.objects, self.deleted_sessions = {}, []

    def begin_reference_upload(self, key, content_type, size, origin=None):
        return f'https://storage.googleapis.com/upload/storage/v1/b/aistudio-media-bucket/o?upload_id={uuid4().hex}'

    def upload_metadata(self, key):
        if key not in self.objects:
            raise MediaNotFoundError(key)
        return {'size': len(self.objects[key]), 'contentType': 'image/png', 'generation': '1', 'crc32c': 'x'}

    def open(self, key, range_header=None):
        raise MediaNotFoundError(key)

    def delete(self, key):
        self.objects.pop(key, None)


class UploadsAcrossTheSwitchTests(TransactionTestCase):
    """An upload begun while S3 was primary (a presigned single PUT) finishes after the store is GCS again."""
    def setUp(self):
        self.user = User.objects.create(id=uuid4(), email='switch@example.test', name='Uploader', role='user',
                                        password_hash='x', password_salt='', created_at=1)
        self.s3 = FakeS3()
        self.s3_only = StorageService(PrefixedS3Adapter(self.s3, BUCKET, prefix=PREFIX))
        self.gcs = FakeGCS()
        self.back_on_gcs = StorageService(self.gcs, ReadOnlyPrefixedS3Adapter(self.s3, BUCKET, prefix=PREFIX))

    def body(self):
        return {'purpose': 'image-reference', 'contentType': 'image/png', 'byteSize': len(PNG), 'filename': 'image.png',
                'requestKey': str(uuid4())}

    def test_a_session_begun_on_s3_finalizes_from_the_s3_fallback_and_is_still_single_put(self):
        session = initialize_upload(self.user.id, self.body(), self.s3_only, origin='https://veevee.ai')
        self.assertEqual(session['uploadProtocol'], 'single-put')
        self.s3.objects[PREFIX + session['key']] = (PNG, 'image/png')            # the browser's PUT, after the switch
        status = upload_status(self.user.id, session['uploadId'], self.back_on_gcs)
        self.assertEqual((status['uploadProtocol'], status['uploadUrl']), ('single-put', session['uploadUrl']))
        ready = finalize_upload(self.user.id, session['uploadId'], self.back_on_gcs)
        self.assertEqual((ready['state'], ready['ref']), ('ready', '/api/media/' + session['key']))
        self.assertNotIn('uploadProtocol', ready)

    def test_an_incomplete_s3_session_is_incomplete_not_an_error_on_gcs(self):
        session = initialize_upload(self.user.id, self.body(), self.s3_only)
        with self.assertRaises(UploadError) as incomplete:
            finalize_upload(self.user.id, session['uploadId'], self.back_on_gcs)
        self.assertEqual(incomplete.exception.code, 'UPLOAD_INCOMPLETE')

    def test_cancelling_an_s3_session_on_gcs_makes_no_gcs_session_request_and_never_touches_s3(self):
        session = initialize_upload(self.user.id, self.body(), self.s3_only)
        self.s3.objects[PREFIX + session['key']] = (PNG, 'image/png')
        with patch('requests.delete') as delete:
            self.assertEqual(cancel_upload(self.user.id, session['uploadId'], self.back_on_gcs)['state'], 'cancelled')
        delete.assert_not_called()
        self.assertIn(PREFIX + session['key'], self.s3.objects, 'the read-only S3 fallback is never written or deleted')

    def test_new_gcs_sessions_use_the_resumable_protocol(self):
        session = initialize_upload(self.user.id, self.body(), self.back_on_gcs, origin='https://veevee.ai')
        self.assertNotIn('uploadProtocol', session)
        self.assertTrue(session['uploadUrl'].startswith('https://storage.googleapis.com/'))
        self.gcs.objects[session['key']] = PNG
        self.assertNotIn('uploadProtocol', upload_status(self.user.id, session['uploadId'], self.back_on_gcs))


# -- the copy -----------------------------------------------------------------------------------------------------

def b64(digest):
    return base64.b64encode(digest).decode()


class FakeBlob:
    def __init__(self, bucket, name, data=None, content_type=None):
        self.bucket, self.name, self.chunk_size = bucket, name, None
        self.metadata = None
        self.cache_control = self.content_disposition = self.content_language = None
        if data is not None:
            self.set(data, content_type)

    def set(self, data, content_type):
        crc = s3_to_gcs._crc32c()
        crc.update(data)
        self.size, self.content_type, self.generation = len(data), content_type, 7
        self.md5_hash, self.crc32c, self.data = b64(hashlib.md5(data).digest()), b64(crc.digest()), data

    def upload_from_file(self, stream, size=None, content_type=None, checksum=None, if_generation_match=None, timeout=None):
        if self.bucket.fail_uploads:
            raise IOError('upload broke')
        if if_generation_match == 0 and self.name in self.bucket.objects:
            error = Exception('412 precondition')
            error.code = 412
            raise error
        data = stream.read()
        assert len(data) == size
        stored = FakeBlob(self.bucket, self.name, self.bucket.corrupt(data), content_type)
        stored.metadata, stored.cache_control = self.metadata, self.cache_control
        self.bucket.objects[self.name] = stored
        self.bucket.writes.append(self.name)


class FakeBucket:
    def __init__(self):
        self.objects, self.writes, self.fail_uploads, self.corrupt = {}, [], False, lambda data: data

    def put(self, name, data, content_type='image/png'):
        self.objects[name] = FakeBlob(self, name, data, content_type)

    def get_blob(self, name, timeout=None):
        return self.objects.get(name)

    def blob(self, name, chunk_size=None):
        return FakeBlob(self, name)


class FakeBody(io.BytesIO):
    pass


class CopyS3(FakeS3):
    """FakeS3 plus listing, with the metadata the copy reads."""
    def __init__(self):
        super().__init__()
        self.modified, self.gets = {}, []
        self.writes = []

    def add(self, key, data, content_type='image/png', modified=datetime(2026, 12, 9, 15, tzinfo=dt_timezone.utc)):
        self.objects[key] = (data, content_type)
        self.modified[key] = modified

    def get_paginator(self, name):
        outer = self

        class Pages:
            def paginate(self, Bucket, Prefix):
                keys = sorted(key for key in outer.objects if key.startswith(Prefix))
                for start in range(0, max(len(keys), 1), 2):
                    yield {'Contents': [{'Key': key, 'Size': len(outer.objects[key][0]),
                                         'ETag': '"%s"' % hashlib.md5(outer.objects[key][0]).hexdigest(),
                                         'LastModified': outer.modified[key]} for key in keys[start:start + 2]]}
        return Pages()

    def head_object(self, Bucket, Key):
        result = super().head_object(Bucket, Key)
        data = self.objects[Key][0]
        return {**result, 'ETag': '"%s"' % hashlib.md5(data).hexdigest(), 'LastModified': self.modified[Key]}

    def get_object(self, Bucket, Key, Range=None, IfMatch=None):
        self.gets.append(Key)
        data, content_type = self.objects[Key]
        return {'Body': FakeBody(data), 'ContentType': content_type, 'Metadata': {'kept': 'yes'}, 'CacheControl': 'no-store'}

    def put_object(self, *args, **kwargs):
        self.writes.append('put')

    def delete_object(self, *args, **kwargs):
        self.writes.append('delete')


class CopyTests(SimpleTestCase):
    def setUp(self):
        self.s3, self.gcs = CopyS3(), FakeBucket()
        self.manifest = tempfile.TemporaryFile('w+')
        self.addCleanup(self.manifest.close)

    def copier(self, **kwargs):
        return s3_to_gcs.Copier(self.s3, BUCKET, self.gcs, prefix=PREFIX, manifest=self.manifest, workers=2, **kwargs)

    def records(self):
        self.manifest.seek(0)
        return [json.loads(line) for line in self.manifest]

    def run_copy(self, **kwargs):
        copier = self.copier(**kwargs)
        return copier, list(copier.run(copier.list_objects(since=kwargs.pop('since', None))))

    def test_a_dry_run_reads_and_counts_but_writes_nothing(self):
        self.s3.add(PREFIX + 'generations/a.png', PNG)
        self.s3.add(PREFIX + 'generations/b.png', PNG + b'2')
        self.s3.add('generations/outside-the-prefix.png', PNG)
        copier = self.copier()
        records = list(copier.run(copier.list_objects()))
        self.assertEqual({r['status'] for r in records}, {s3_to_gcs.WOULD_COPY})
        self.assertEqual(copier.summary()['objects'], 2)
        self.assertEqual((self.gcs.objects, self.s3.gets, self.s3.writes), ({}, [], []))

    def test_an_execute_run_copies_name_for_name_and_verifies_each_object(self):
        self.s3.add(PREFIX + 'generations/a.png', PNG)
        self.s3.add(PREFIX + 'thumbs/512/generations/a.png.webp', b'RIFFthumb', 'image/webp')
        self.s3.add(PREFIX + 'exports/zip-1.zip', b'PK' * 100, 'application/zip')
        copier = self.copier(execute=True)
        records = list(copier.run(copier.list_objects()))
        self.assertEqual({r['status'] for r in records}, {s3_to_gcs.COPIED})
        self.assertEqual(sorted(self.gcs.objects), sorted(self.s3.objects))
        stored = self.gcs.objects[PREFIX + 'generations/a.png']
        self.assertEqual((stored.data, stored.content_type), (PNG, 'image/png'))
        self.assertEqual((stored.metadata, stored.cache_control), ({'kept': 'yes'}, 'no-store'))
        entry = next(r for r in self.records() if r['key'] == PREFIX + 'generations/a.png')
        self.assertEqual((entry['size'], entry['sha256'], entry['md5'], entry['status']),
                         (len(PNG), hashlib.sha256(PNG).hexdigest(), b64(hashlib.md5(PNG).digest()), 'copied'))
        self.assertEqual(self.s3.writes, [], 'S3 is only ever read')
        self.assertEqual(copier.summary()['bytes'], sum(len(v[0]) for v in self.s3.objects.values()))

    def test_a_second_run_is_idempotent_and_a_resume_copies_only_what_is_left(self):
        self.s3.add(PREFIX + 'generations/a.png', PNG)
        self.run_copy(execute=True)
        self.s3.add(PREFIX + 'generations/late.png', PNG + b'late')            # written to S3 after the first pass
        gets = len(self.s3.gets)
        copier, records = self.run_copy(execute=True)
        self.assertEqual({r['key']: r['status'] for r in records},
                         {PREFIX + 'generations/a.png': s3_to_gcs.IDENTICAL, PREFIX + 'generations/late.png': s3_to_gcs.COPIED})
        self.assertEqual(self.s3.gets[gets:], [PREFIX + 'generations/late.png'], 'identical objects are not downloaded again')
        self.assertEqual(self.gcs.writes.count(PREFIX + 'generations/a.png'), 1)

    def test_it_never_overwrites_a_different_object_and_reports_the_conflict(self):
        self.s3.add(PREFIX + 'generations/a.png', PNG)
        self.gcs.put(PREFIX + 'generations/a.png', b'someone else')
        copier, records = self.run_copy(execute=True)
        self.assertEqual(records[0]['status'], s3_to_gcs.CONFLICT)
        self.assertEqual(self.gcs.objects[PREFIX + 'generations/a.png'].data, b'someone else')
        self.assertEqual(self.gcs.writes, [])

    def test_an_object_created_by_another_writer_during_the_copy_is_judged_not_replaced(self):
        self.s3.add(PREFIX + 'generations/a.png', PNG)
        original = FakeBucket.blob

        def blob(name, chunk_size=None):
            self.gcs.put(name, PNG)       # the other writer wins the race right before our create
            return original(self.gcs, name, chunk_size)
        self.gcs.blob = blob
        copier, records = self.run_copy(execute=True)
        self.assertEqual(records[0]['status'], s3_to_gcs.IDENTICAL)
        self.assertEqual(self.gcs.writes, [])

    def test_a_copy_that_does_not_verify_or_fails_is_reported_failed(self):
        self.s3.add(PREFIX + 'generations/a.png', PNG)
        self.gcs.corrupt = lambda data: data[:-1] + b'!'
        copier, records = self.run_copy(execute=True)
        self.assertEqual(records[0]['status'], s3_to_gcs.FAILED)
        self.assertIn('does not match', records[0]['error'])
        self.gcs.corrupt, self.gcs.fail_uploads = (lambda data: data), True
        self.gcs.objects.clear()
        copier, records = self.run_copy(execute=True)
        self.assertEqual(records[0]['status'], s3_to_gcs.FAILED)
        self.assertEqual(copier.totals[s3_to_gcs.FAILED]['objects'], 1)

    def test_a_truncated_s3_read_is_not_copied(self):
        self.s3.add(PREFIX + 'generations/a.png', PNG)
        original = self.s3.get_object
        self.s3.get_object = lambda **kwargs: {**original(**kwargs), 'Body': FakeBody(PNG[:-2])}
        copier, records = self.run_copy(execute=True)
        self.assertEqual(records[0]['status'], s3_to_gcs.FAILED)
        self.assertEqual(self.gcs.objects, {})

    def test_since_selects_only_newer_s3_objects(self):
        self.s3.add(PREFIX + 'generations/old.png', PNG, modified=datetime(2026, 12, 1, tzinfo=dt_timezone.utc))
        self.s3.add(PREFIX + 'generations/new.png', PNG)
        copier = self.copier(execute=True)
        records = list(copier.run(copier.list_objects(since=datetime(2026, 12, 9, 14, tzinfo=dt_timezone.utc))))
        self.assertEqual([r['key'] for r in records], [PREFIX + 'generations/new.png'])

    def test_referenced_keys_are_covered_copied_from_either_s3_name_or_reported_missing(self):
        self.gcs.put('generations/in-gcs.png', PNG)
        self.s3.add(PREFIX + 'generations/s3-era.png', PNG)
        self.s3.add('thumbs/512/generations/pre-switch.png.webp', b'thumb', 'image/webp')
        copier = self.copier(execute=True)
        found = {key: copier.reconcile_key(key) for key in (
            'generations/in-gcs.png', 'generations/s3-era.png', 'thumbs/512/generations/pre-switch.png.webp', 'generations/gone.png')}
        self.assertEqual({key: r['status'] for key, r in found.items()}, {
            'generations/in-gcs.png': s3_to_gcs.COVERED, 'generations/s3-era.png': s3_to_gcs.COPIED,
            'thumbs/512/generations/pre-switch.png.webp': s3_to_gcs.COPIED, 'generations/gone.png': s3_to_gcs.MISSING_EVERYWHERE})
        self.assertIn(PREFIX + 'generations/s3-era.png', self.gcs.objects)
        self.assertIn('thumbs/512/generations/pre-switch.png.webp', self.gcs.objects)

    def test_json_documents_yield_every_media_reference(self):
        document = {'nodes': [{'src': '/api/media/generations/a.png?x=1', 'n': 3},
                              {'layers': [{'url': '/api/media/generations/b%20c.png'}]}], 'text': 'plain'}
        self.assertEqual(s3_to_gcs.json_media_keys(document), {'generations/a.png', 'generations/b c.png'})

    def test_key_file_lines(self):
        parse = s3_to_gcs.parse_key_line
        self.assertEqual((parse('generations/a.png\n'), parse('/api/media/generations/a.png'), parse('# note'), parse('  ')),
                         ('generations/a.png', 'generations/a.png', None, None))
        self.assertIsNone(parse('../etc/passwd'))


class CopyCommandTests(SimpleTestCase):
    def test_it_refuses_unsafe_configuration_before_any_connection(self):
        for options, message in (({'s3_bucket': 'a', 'gcs_bucket': 'a', 'prefix': PREFIX}, 'same'),
                                 ({'s3_bucket': 'a', 'gcs_bucket': 'b', 'prefix': ''}, 'prefix is required'),
                                 ({'s3_bucket': 'a', 'gcs_bucket': 'b', 'prefix': '/x/'}, 'relative'),
                                 ({'s3_bucket': '', 'gcs_bucket': 'b', 'prefix': PREFIX}, 'required')):
            with self.subTest(options), self.assertRaisesRegex(CommandError, message):
                call_command('copy_media_s3_to_gcs', **options)


class ReferencedKeysTests(TransactionTestCase):
    def test_rows_created_since_the_cutoff_name_their_storage_keys(self):
        from apps.generation.models import Generation
        from apps.assets.models import Asset
        user = User.objects.create(id=uuid4(), email='ref@example.test', name='R', role='user', password_hash='x',
                                   password_salt='', created_at=2_000, avatar_url='/api/media/avatars/new.png')
        User.objects.create(id=uuid4(), email='old@example.test', name='O', role='user', password_hash='x',
                            password_salt='', created_at=10, avatar_url='/api/media/avatars/old.png')
        Generation.objects.create(kind='image', status='succeeded', prompt='p', model='m', aspect_ratio='1:1',
            url='/api/media/generations/new.png', poster=None, reference_images=['/api/media/uploads/ref-1'],
            user_id=user.id, created_at=2_000, updated_at=2_000)
        Generation.objects.create(kind='image', status='succeeded', prompt='p', model='m', aspect_ratio='1:1',
            url='/api/media/generations/old.png', created_at=10, updated_at=10)
        Asset.objects.create(kind='character', name='n', slug='n', images=[{'url': '/api/media/assets/new.png'}],
                             created_at=2_000, updated_at=2_000)
        UploadSession.objects.create(actor_id=user.id, key='uploads/image-reference/x', purpose='image-reference',
            content_type='image/png', byte_size=1, expires_at=datetime(2030, 1, 1, tzinfo=dt_timezone.utc))
        keys = s3_to_gcs.referenced_keys(1_000)
        self.assertEqual(set(keys), {'avatars/new.png', 'generations/new.png', 'uploads/ref-1', 'assets/new.png',
                                     'uploads/image-reference/x'})
