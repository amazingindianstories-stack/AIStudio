"""Portrait pool while jobs wait: unused unexpired portraits are evicted for a waiter, a confirmed uncertain registration
expires, a waiting job keeps its place, the slot it frees comes back to it, and multi-face jobs cannot hold the pool between
them until both time out."""
import hashlib
from unittest.mock import patch

from apps.admin_dashboard.models import AppSetting
from apps.generation.models import Generation
from apps.generation.services import executor, portrait_prepare
from apps.media.models import UploadSession

from . import managed_pool
from .models import ManagedPortraitAsset, ManagedPortraitPin, ManagedPortraitWait
from .test_portrait_gallery import GalleryBase, face_variant, pause

HOUR = 3600 * 1000


def name_of(n):
    return managed_pool.NAME_PREFIX + hashlib.sha256(face_variant(n)).hexdigest()[:40]


def asset_of(n):
    return ManagedPortraitAsset.objects.exclude(status='DELETED').get(content_sha256=managed_pool.content_sha256(face_variant(n)))


class PoolWaitingTests(GalleryBase):
    def capacity(self, n):
        AppSetting.objects.update_or_create(key='portraitPoolCapacity', defaults={'value': str(n), 'updated_at': 0})

    def provider_status(self, generation_id):
        return Generation.objects.get(pk=generation_id).provider_status

    def line(self):
        return [claimant[1] for claimant in managed_pool._claimants()]

    def live_names(self):
        return sorted(asset['Name'] for asset in self.fake.assets.values() if asset['Status'] != 'Deleted')

    def again(self, generation_id):
        Generation.objects.filter(pk=generation_id).update(next_poll_at=0)
        executor.process_generation(generation_id, heartbeat=False)

    def test_an_unused_portrait_that_has_not_expired_is_evicted_for_a_waiting_job(self):
        self.capacity(2)
        self.assertEqual(self.run_worker(self.enqueue([self.upload(face_variant(1))])).status, 'succeeded')
        pause()
        self.assertEqual(self.run_worker(self.enqueue([self.upload(face_variant(2))])).status, 'succeeded')
        oldest = asset_of(1)
        self.assertGreater(oldest.expires_at, managed_pool.now_ms() + 3 * HOUR, 'hours before it expires')
        self.assertFalse(ManagedPortraitPin.objects.exists(), 'nothing uses it')
        self.assertEqual(self.run_worker(self.enqueue([self.upload(face_variant(3))])).status, 'succeeded')
        oldest.refresh_from_db()
        self.assertEqual((oldest.status, oldest.receipt['delete']['reason']), ('DELETED', 'evicted'))
        self.assertEqual(self.live_names(), sorted([name_of(2), name_of(3)]), 'the least recently used one went, remotely too')

    def test_an_uncertain_registration_confirmed_later_expires_after_the_ttl(self):
        job = self.enqueue([self.upload(face_variant(1))])
        original = self.fake.asset_api

        def lost(action, body):
            status, payload = original(action, body)
            if action == 'CreateAsset':
                raise ConnectionError('response lost after BytePlus accepted it')
            return status, payload
        with patch.object(self.fake, 'asset_api', lost):
            executor.process_generation(job, heartbeat=False)
        self.assertEqual(ManagedPortraitAsset.objects.get().status, 'UNCERTAIN')
        Generation.objects.filter(pk=job).update(status='cancelled')         # the artist gives up before the reconcile
        for item in self.fake.assets.values():
            item['Status'] = 'Active'                                         # BytePlus finished processing it meanwhile
        before = managed_pool.now_ms()
        managed_pool.janitor()
        asset = ManagedPortraitAsset.objects.get()
        self.assertEqual(asset.status, 'ACTIVE')
        self.assertFalse(ManagedPortraitPin.objects.exists())
        self.assertGreaterEqual(asset.expires_at, before + 4 * HOUR, 'its expiry starts when it is confirmed')
        self.assertLessEqual(asset.expires_at, managed_pool.now_ms() + 4 * HOUR)
        managed_pool.janitor(now=managed_pool.now_ms() + 3 * HOUR)
        asset.refresh_from_db()
        self.assertEqual(asset.status, 'ACTIVE', 'not before the TTL')
        report = managed_pool.janitor(now=managed_pool.now_ms() + 5 * HOUR)
        asset.refresh_from_db()
        self.assertEqual((report['expired'], asset.status, asset.receipt['delete']['reason']), (1, 'DELETED', 'expired'))
        self.assertEqual(self.fake.live_asset_count(), 0, 'its BytePlus slot is freed')

    def held(self, n):
        """An ACTIVE asset for face n, pinned by a queued job."""
        job = self.enqueue([self.upload(face_variant(n))])
        key = UploadSession.objects.get(pk=self.upload(face_variant(n))['referenceId']).key
        for _ in range(2):
            managed_pool.ensure(face_variant(n), key, job, Generation.objects.get(pk=job).user_id, storage=self.storage)
        return asset_of(n)

    def test_an_active_portrait_without_an_expiry_expires_after_the_ttl_from_its_last_use(self):
        self.assertEqual(self.run_worker(self.enqueue([self.upload(face_variant(1))])).status, 'succeeded')
        self.assertEqual(self.run_worker(self.enqueue([self.upload(face_variant(2))])).status, 'succeeded')
        pinned = self.held(3)
        now = managed_pool.now_ms()
        ManagedPortraitAsset.objects.filter(pk__in=[asset_of(1).pk, pinned.pk]).update(expires_at=None, last_used_at=now - 5 * HOUR)
        ManagedPortraitAsset.objects.filter(pk=asset_of(2).pk).update(expires_at=None, last_used_at=now - 3 * HOUR)
        old, recent = asset_of(1), asset_of(2)
        report = managed_pool.janitor()
        self.assertEqual(report['expired'], 1)
        old.refresh_from_db()
        self.assertEqual((old.status, old.receipt['delete']['reason']), ('DELETED', 'expired'))
        self.assertNotIn(name_of(1), self.live_names(), 'deleted remotely too')
        recent.refresh_from_db()
        pinned.refresh_from_db()
        self.assertEqual(recent.status, 'ACTIVE', 'its last use plus the TTL is still ahead')
        self.assertEqual(pinned.status, 'ACTIVE', 'a pinned portrait never expires')
        self.assertEqual(self.live_names(), sorted([name_of(2), name_of(3)]))

    def test_a_job_leaves_the_line_when_the_frame_extractor_is_busy_and_no_slot_wait_remains(self):
        self.capacity(1)
        self.held(1)
        a = self.enqueue([self.upload(face_variant(2))])
        executor.process_generation(a, heartbeat=False)
        self.assertEqual(self.line(), [str(a)])
        self.capacity(2)                                                       # a slot frees up for A's face
        with patch.object(portrait_prepare, 'video_clips', return_value=None):
            self.again(a)
        self.assertIn(asset_of(2).status, ('REGISTERING', 'PROCESSING', 'ACTIVE'), 'A took the free slot')
        self.assertEqual(self.line(), [], 'A no longer waits for a slot, so it does not hold the line')

    def test_a_job_leaves_the_line_when_preparing_fails_after_its_faces_got_slots(self):
        self.capacity(1)
        self.held(1)
        a = self.enqueue([self.upload(face_variant(2))])
        executor.process_generation(a, heartbeat=False)
        self.assertEqual(self.line(), [str(a)])
        self.capacity(2)
        with patch.object(portrait_prepare, 'video_clips', side_effect=RuntimeError('extractor crashed')):
            self.again(a)
        self.assertEqual(self.provider_status(a), portrait_prepare.WAITING_STATUS)
        self.assertEqual(self.line(), [])

    def test_a_job_with_a_new_face_and_a_shared_face_keeps_its_place_in_line(self):
        self.capacity(2)
        holder1 = self.enqueue([self.upload(face_variant(1))])
        executor.process_generation(holder1, heartbeat=False)                 # pins face 1 (queued, not yet run)
        holder2 = self.enqueue([self.upload(face_variant(2))])
        executor.process_generation(holder2, heartbeat=False)                 # pins face 2: the pool is full of pinned assets
        pause()
        a = self.enqueue([self.upload(face_variant(3)), self.upload(face_variant(1))])    # new face first, shared face second
        executor.process_generation(a, heartbeat=False)
        self.assertEqual(self.provider_status(a), portrait_prepare.WAITING_STATUS)
        self.assertEqual(self.line(), [str(a)], 'waiting for a slot and in line')
        self.assertTrue(ManagedPortraitPin.objects.filter(generation_id=a, asset=asset_of(1)).exists(), 'holds the shared face')
        pause()
        b = self.enqueue([self.upload(face_variant(4))])
        executor.process_generation(b, heartbeat=False)
        self.assertEqual(self.line(), [str(a), str(b)])
        self.assertEqual(self.run_worker(holder2).status, 'succeeded')       # face 2 is now unused: one slot can be made
        executor.process_generation(b, heartbeat=False)
        self.assertEqual(self.provider_status(b), portrait_prepare.WAITING_STATUS, 'the later job does not take the slot')
        self.assertNotIn(name_of(4), [asset['Name'] for asset in self.fake.assets.values()])
        self.assertEqual(self.run_worker(a).status, 'succeeded')
        self.assertEqual(self.run_worker(b).status, 'succeeded')
        names = [asset['Name'] for asset in self.fake.assets.values()]
        self.assertLess(names.index(name_of(3)), names.index(name_of(4)), 'slots went in waiting order')

    def test_a_shared_face_first_does_not_reset_the_place_in_line(self):
        self.capacity(1)
        holder = self.enqueue([self.upload(face_variant(1))])
        executor.process_generation(holder, heartbeat=False)
        a = self.enqueue([self.upload(face_variant(1)), self.upload(face_variant(3))])    # shared face first, new face second
        executor.process_generation(a, heartbeat=False)
        first = ManagedPortraitWait.objects.get(generation_id=a).queued_at
        pause()
        b = self.enqueue([self.upload(face_variant(4))])
        executor.process_generation(b, heartbeat=False)
        pause()
        self.again(a)                                                          # A's second pass while the pool is still full
        self.assertEqual(ManagedPortraitWait.objects.get(generation_id=a).queued_at, first)
        self.assertEqual(self.line(), [str(a), str(b)], 'B does not overtake A')

    def test_the_slot_a_waiting_job_frees_comes_back_to_it(self):
        self.capacity(1)
        self.assertEqual(self.run_worker(self.enqueue([self.upload(face_variant(1))])).status, 'succeeded')   # unused asset
        a = self.enqueue([self.upload(face_variant(2))])
        executor.process_generation(a, heartbeat=False)                       # A evicts it ("Making room...")
        self.assertEqual(Generation.objects.get(pk=a).progress_message, portrait_prepare.MESSAGES['portrait_evicting'])
        self.assertEqual(list(ManagedPortraitWait.objects.filter(generation_id=a).values_list('reason', flat=True)), ['portrait_pool_full'])
        self.assertEqual(self.line(), [str(a)])
        self.add(face_variant(3), names={0: 'Hero close-up'})                 # an artist uploads a Gallery portrait a moment later
        self.settle_uploads()
        upload = ManagedPortraitAsset.objects.get(origin='upload')
        self.assertEqual(upload.status, 'QUEUED', 'the upload waits behind A instead of taking the slot A freed')
        self.assertEqual(self.run_worker(a).status, 'succeeded')
        self.assertEqual(ManagedPortraitAsset.objects.filter(receipt__delete__reason='evicted').count(), 1, 'only one portrait was evicted for A')
        self.settle_uploads()                                                  # A is done: its face is unused, the upload evicts it
        upload.refresh_from_db()
        self.assertEqual(upload.status, 'ACTIVE')
        self.assertIn(('Hero close-up', 'ready'), [(p['name'], p['state']) for p in self.listing()['portraits']])

    def test_two_multi_face_jobs_that_each_get_their_first_face_at_once_both_finish(self):
        self.capacity(2)
        ra = [self.upload(face_variant(1)), self.upload(face_variant(2))]
        rb = [self.upload(face_variant(3)), self.upload(face_variant(4))]
        a, b = self.enqueue(ra), self.enqueue(rb)
        key = lambda ref: UploadSession.objects.get(pk=ref['referenceId']).key
        user = Generation.objects.get(pk=a).user_id
        # Two workers prepare A and B at the same moment: each gets its first face before the other asks for its second.
        managed_pool.ensure(face_variant(1), key(ra[0]), a, user, storage=self.storage)
        managed_pool.ensure(face_variant(3), key(rb[0]), b, user, storage=self.storage)
        submitted = {}
        original = portrait_prepare.assets_for

        def at_submission(generation_id):
            found = original(generation_id)
            pinned = set(ManagedPortraitPin.objects.filter(generation_id=generation_id, asset__status='ACTIVE')
                         .values_list('asset__byteplus_asset_id', flat=True))
            submitted[str(generation_id)] = (sorted(found.values()), sorted(pinned))
            return found
        with patch.object(portrait_prepare, 'assets_for', at_submission):
            for _ in range(20):
                for job in (a, b):
                    if Generation.objects.get(pk=job).status not in ('succeeded', 'failed'):
                        self.again(job)
        rows = {job: Generation.objects.get(pk=job) for job in (a, b)}
        self.assertEqual([rows[a].status, rows[b].status], ['succeeded', 'succeeded'], [rows[a].error, rows[b].error])
        for job in (a, b):
            sent, pinned = submitted[str(job)]
            self.assertEqual(len(sent), 2, 'both faces went as assets')
            self.assertEqual(sent, pinned, 'every asset it submitted with was pinned by it at submission')
        self.assertEqual(len(self.fake.seedance_payloads), 2)
        for index in (0, 1):
            refs = self.submitted_refs(index)
            self.assertEqual(len(refs), 2)
            self.assertTrue(all(ref.startswith('asset://') for ref in refs), refs)

    def test_only_a_job_behind_someone_else_lets_go_of_the_active_assets_only_it_holds(self):
        self.capacity(4)
        holder, a, b = (self.enqueue([self.upload(face_variant(n))]) for n in (1, 2, 3))
        user = Generation.objects.get(pk=a).user_id

        def hold(n, job, passes=2):
            key = UploadSession.objects.get(pk=self.upload(face_variant(n))['referenceId']).key
            for _ in range(passes):
                outcome = managed_pool.ensure(face_variant(n), key, job, user, storage=self.storage)
            return outcome
        hold(1, holder)
        hold(2, a)
        hold(1, b)                                                             # shared with the holder
        hold(3, b)                                                             # only B's
        hold(7, b, passes=1)                                                   # only B's, still processing
        self.assertEqual(hold(5, a, passes=1).reason, 'portrait_pool_full')     # A asks first: nothing can be evicted
        pause()
        self.assertEqual(hold(6, b, passes=1).reason, 'portrait_pool_full')
        self.assertEqual(self.line(), [str(a), str(b)])
        self.assertEqual(asset_of(7).status, 'PROCESSING')
        self.assertEqual(managed_pool.settle_queue(b, True), 1, 'B is behind A: it lets go of face 3 only')
        self.assertEqual(set(ManagedPortraitPin.objects.filter(generation_id=b).values_list('asset_id', flat=True)), {asset_of(1).id, asset_of(7).id})
        self.assertEqual(managed_pool.settle_queue(a, True), 0, 'the first in line keeps its pins')
        self.assertEqual(list(ManagedPortraitPin.objects.filter(generation_id=a).values_list('asset_id', flat=True)), [asset_of(2).id])
        self.assertEqual(hold(5, a, passes=1).reason, 'portrait_evicting', 'the first in line can now evict what B let go')
        self.assertEqual(ManagedPortraitAsset.objects.get(content_sha256=managed_pool.content_sha256(face_variant(3))).status, 'DELETED')
        self.assertEqual(managed_pool.settle_queue(b, False), 0)
        self.assertEqual(self.line(), [str(a)], 'a job that no longer waits for a slot leaves the line')
