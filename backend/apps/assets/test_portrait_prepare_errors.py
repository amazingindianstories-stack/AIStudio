"""Portrait preparation must fail honestly: missing reference media fails at once, other errors are logged and retried for a
bounded time without costing a waiting job its place in the slot queue."""
import hashlib
from unittest.mock import patch

from apps.admin_dashboard.models import AppSetting
from apps.generation.models import Generation
from apps.generation.services import executor, portrait_prepare

from . import managed_pool
from .models import ManagedPortraitWait
from .test_portrait_gallery import GalleryBase, face_variant, landscape, pause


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

    def test_unexpected_errors_retry_for_two_minutes_from_the_first_then_fail_honestly_with_tracebacks(self):
        job = self.enqueue([self.upload(face_variant(1))])
        start = 1_000_000_000_000
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR') as logs:
            for elapsed in range(0, executor.PORTRAIT_ERROR_RETRY_MS, 15000):
                self.again(job, start + elapsed)
                row = Generation.objects.get(pk=job)
                self.assertEqual(row.status, 'queued', f'still retrying {elapsed // 1000} s after the first error')
                self.assertEqual(row.progress_message, portrait_prepare.MESSAGES['portrait_error'])
            self.again(job, start + executor.PORTRAIT_ERROR_RETRY_MS)
        row = Generation.objects.get(pk=job)
        self.assertEqual(row.status, 'failed')
        self.assertEqual(row.error, managed_pool.PORTRAIT_ERROR)
        self.assertNotIn('busy', row.error)
        self.assertIn('not charged', row.error)
        self.assertEqual(len(logs.records), executor.PORTRAIT_ERROR_RETRY_MS // 15000 + 1)
        self.assertTrue(all(record.exc_info and 'boom' in str(record.exc_info[1]) for record in logs.records), 'every failure logs its traceback')
        self.assertFalse(AppSetting.objects.filter(key__startswith=portrait_prepare.ERROR_KEY).exists(), 'the streak ends with the job')
        self.assertEqual(self.fake.seedance_payloads, [], 'nothing was submitted')

    def test_errors_are_not_bounded_by_the_pool_wait_limit(self):
        AppSetting.objects.update_or_create(key='portraitQueueWaitMinutes', defaults={'value': '1', 'updated_at': 0})
        job = self.enqueue([self.upload(face_variant(1))])
        start = 1_000_000_000_000
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR'):
            self.again(job, start)
            self.again(job, start + 90_000)
            self.assertEqual(Generation.objects.get(pk=job).status, 'queued', 'past the 1-minute pool limit, still inside the error window')
            self.again(job, start + executor.PORTRAIT_ERROR_RETRY_MS)
        self.assertEqual(Generation.objects.get(pk=job).error, managed_pool.PORTRAIT_ERROR)

    def test_the_error_window_starts_again_once_preparing_works(self):
        job = self.enqueue([self.upload(face_variant(1))])
        start = 1_000_000_000_000
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR'):
            self.again(job, start)
            self.again(job, start + 105_000)
        with patch.object(portrait_prepare, 'prepare', return_value=managed_pool.wait('portrait_pool_full', 15000)):
            self.again(job, start + 110_000)
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR'):
            self.again(job, start + 125_000)
            self.again(job, start + 230_000)
            self.assertEqual(Generation.objects.get(pk=job).status, 'queued', 'a new streak counts from its own first error')
            self.again(job, start + 245_000)
        self.assertEqual(Generation.objects.get(pk=job).error, managed_pool.PORTRAIT_ERROR)

    def test_the_janitor_drops_the_error_streak_of_a_job_that_is_no_longer_queued(self):
        job = self.enqueue([self.upload(face_variant(1))])
        kept = self.enqueue([self.upload(face_variant(2))])
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR'):
            self.again(job, 1_000_000_000_000)
            self.again(kept, 1_000_000_000_000)
        Generation.objects.filter(pk=job).update(status='failed')
        managed_pool.janitor()
        self.assertEqual(list(AppSetting.objects.filter(key__startswith=portrait_prepare.ERROR_KEY).values_list('key', flat=True)),
                         [portrait_prepare.ERROR_KEY + kept])

    def test_an_error_does_not_cost_the_first_waiting_job_its_place_in_the_slot_queue(self):
        AppSetting.objects.create(key='portraitPoolCapacity', value='1', updated_at=0)
        holder = self.enqueue([self.upload(face_variant(1))])
        executor.process_generation(holder, heartbeat=False)                 # registers and pins the only slot
        pause()
        first = self.enqueue([self.upload(face_variant(2))])
        executor.process_generation(first, heartbeat=False)                  # first in line: the pool is full
        pause()
        later = self.enqueue([self.upload(face_variant(3))])
        executor.process_generation(later, heartbeat=False)                  # waits behind it
        place = ManagedPortraitWait.objects.values('reason', 'started_at', 'queued_at').get(generation_id=first)
        self.assertEqual(place['reason'], 'portrait_pool_full')
        with patch.object(self.storage, 'read', side_effect=RuntimeError('S3 read timed out')), self.assertLogs('veevee.generation', level='ERROR'):
            executor.process_generation(first, heartbeat=False)
        self.assertEqual(Generation.objects.get(pk=first).status, 'queued')
        self.assertEqual(ManagedPortraitWait.objects.values('reason', 'started_at', 'queued_at').get(generation_id=first), place)
        self.assertEqual(self.run_worker(holder).status, 'succeeded')        # its slot is now free to evict
        executor.process_generation(later, heartbeat=False)
        self.assertEqual(Generation.objects.get(pk=later).provider_status, portrait_prepare.WAITING_STATUS, 'the later job does not take the slot')
        self.assertEqual(self.run_worker(first).status, 'succeeded')
        names = [asset['Name'] for asset in self.fake.assets.values()]
        self.assertEqual(names[:2], ['veevee-' + hashlib.sha256(face_variant(n)).hexdigest()[:40] for n in (1, 2)], 'the first in line got the freed slot')

    def test_a_pool_wait_after_an_error_does_not_inherit_the_error_streak(self):
        job = self.enqueue([self.upload(face_variant(1))])
        with patch.object(portrait_prepare, 'prepare', side_effect=RuntimeError('boom')), self.assertLogs('veevee.generation', level='ERROR'):
            self.again(job)
        self.assertTrue(AppSetting.objects.filter(key=portrait_prepare.ERROR_KEY + job).exists())
        with patch.object(portrait_prepare, 'prepare', return_value=managed_pool.wait('portrait_pool_full', 15000)):
            self.again(job)
        self.assertFalse(AppSetting.objects.filter(key=portrait_prepare.ERROR_KEY + job).exists())

    def again(self, job, now=None):
        Generation.objects.filter(pk=job).update(next_poll_at=0)
        if now is None:
            executor.process_generation(job, heartbeat=False)
            return
        with patch.object(executor, 'now_ms', return_value=now):
            executor.process_generation(job, heartbeat=False)
