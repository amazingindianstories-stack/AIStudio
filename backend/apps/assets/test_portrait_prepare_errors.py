"""Portrait preparation must fail honestly: missing reference media fails at once, other errors are logged and bounded."""
import logging
from unittest.mock import patch

from apps.generation.models import Generation
from apps.generation.services import executor, portrait_prepare

from . import managed_pool
from .models import ManagedPortraitWait
from .test_portrait_gallery import GalleryBase, face_variant, landscape


class PortraitPrepareErrorTests(GalleryBase):
    def stored_keys(self, *refs):
        return [portrait_prepare.storage_key(ref) for ref in refs]

    def test_reference_media_that_is_gone_from_storage_fails_the_job_at_once_and_uncharged(self):
        ref = self.upload(landscape(1))
        job = self.enqueue([ref])
        for key in list(self.storage.primary.objects):
            if key.startswith('uploads/'):
                self.storage.primary.delete(key)         # S3-primary with no fallback: the object is not coming back
        executor.process_generation(job, heartbeat=False)
        row = Generation.objects.get(pk=job)
        self.assertEqual(row.status, 'failed', 'no retry loop and no wait for the 15-minute limit')
        self.assertEqual(row.error, managed_pool.PORTRAIT_REFERENCE_MISSING)
        self.assertIn('no longer available', row.error)
        self.assertIn('upload', row.error.lower())
        self.assertIn('not charged', row.error)
        self.assertNotIn('busy', row.error)
        self.assertEqual(ManagedPortraitWait.objects.filter(generation_id=job).count(), 0)
        self.assertEqual(self.fake.seedance_payloads, [], 'nothing was submitted')

    def test_an_unexpected_error_is_logged_with_its_traceback_and_stops_after_a_few_attempts(self):
        job = self.enqueue([self.upload(face_variant(1))])
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR') as logs:
            for attempt in range(1, executor.PORTRAIT_ERROR_ATTEMPTS):
                self.again(job)
                self.assertEqual(Generation.objects.get(pk=job).status, 'queued', f'attempt {attempt} retries')
            self.again(job)
        row = Generation.objects.get(pk=job)
        self.assertEqual(row.status, 'failed')
        self.assertEqual(row.error, managed_pool.PORTRAIT_ERROR)
        self.assertNotIn('busy', row.error)
        self.assertIn('not charged', row.error)
        self.assertEqual(len(logs.records), executor.PORTRAIT_ERROR_ATTEMPTS)
        self.assertTrue(all(record.exc_info and 'boom' in str(record.exc_info[1]) for record in logs.records), 'every failure logs its traceback')

    def test_a_pool_wait_after_an_error_does_not_inherit_the_error_count(self):
        job = self.enqueue([self.upload(face_variant(1))])
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR'):
            self.again(job)
        with patch.object(portrait_prepare, 'prepare', return_value=managed_pool.wait('portrait_pool_full', 15000)):
            self.again(job)
        self.assertEqual(portrait_prepare.error_attempts(job), 0)

    def again(self, job):
        Generation.objects.filter(pk=job).update(next_poll_at=0)
        executor.process_generation(job, heartbeat=False)
