"""The composer asks how each reference image goes to Seedance, by its content: a face sheet uploaded twice (or by two
people) is one portrait, and a face the portrait service refused says so in our own words and can be tried again."""
import hashlib
import json
import uuid
from unittest.mock import patch

from django.test import override_settings

from apps.generation.models import Generation

from . import managed_pool
from .models import ManagedPortraitAsset, ReferenceFaceScan
from .test_managed_pool_review import asset_calls
from .test_portrait_gallery import OTHER, GalleryBase, face_variant, landscape


class ReferenceStatusTests(GalleryBase):
    def key(self, ref):
        from apps.media.models import UploadSession
        return UploadSession.objects.get(pk=ref['referenceId']).key

    def states(self, *refs):
        query = '&'.join('ref=' + ref for ref in refs)
        response = self.client.get('/api/portraits/references?' + query)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['references']

    RAW = 'BytePlus asset asset-20261203-abc in group group-xyz: no face found. Request id: 0217962487528042504cb05148e9a08c'

    def refuse_creates(self, message=RAW):
        original = self.fake.asset_api

        def refuse(action, body):
            if action == 'CreateAsset':
                return 400, {'ResponseMetadata': {'Error': {'Code': 'InvalidParameter', 'Message': message}}}
            return original(action, body)
        patcher = patch.object(self.fake, 'asset_api', refuse)
        patcher.start()
        return patcher

    def test_a_face_sheet_uploaded_again_is_the_portrait_registered_from_the_first_upload(self):
        """Production, 2026-12-03: another artist's upload of the identical file registered the portrait, so the Gallery card
        points at their upload. The second upload still goes as that portrait and must say so."""
        image = face_variant(21)
        first = self.upload(image, actor=OTHER)
        self.assertEqual(self.run_worker(self.enqueue([first])).status, 'succeeded')
        portrait = ManagedPortraitAsset.objects.get(status='ACTIVE')
        self.assertEqual(portrait.source_key, self.key(first))
        second = self.upload(image)
        row = self.run_worker(self.enqueue([second]))
        self.assertEqual(row.status, 'succeeded', row.error)
        self.assertEqual(self.submitted_refs(), ['asset://' + portrait.byteplus_asset_id], 'the second upload went as the portrait')
        url = '/api/media/' + self.key(second)
        self.assertNotIn(url, [item['imageUrl'] for item in self.listing()['portraits']], 'a path match cannot find it')
        [state] = self.states(url)
        self.assertEqual((state['reference'], state['state'], state['portrait']['id'], state['portrait']['state']),
                         (url, 'portrait', str(portrait.id), 'ready'))
        self.assertEqual((state['message'], state['retry']), (None, False))

    def test_every_reference_gets_its_own_answer_in_request_order(self):
        face, plain, fresh = face_variant(22), landscape(3), face_variant(23)
        refs = [self.upload(face), self.upload(plain), self.upload(fresh)]
        self.assertEqual(self.run_worker(self.enqueue(refs[:2])).status, 'succeeded')
        urls = ['/api/media/' + self.key(ref) for ref in refs] + ['asset://cgt-123', 'https://elsewhere.example/a.png']
        self.assertEqual([state['state'] for state in self.states(*urls)], ['portrait', 'none', 'unknown', 'untracked', 'untracked'])
        # Expired from the pool: the next generation registers it again, so it still goes as a portrait.
        ManagedPortraitAsset.objects.update(status='DELETED', deleted_at=1)
        self.assertEqual(self.states(urls[0])[0]['state'], 'face')
        # Deleted from the Gallery while a generation held it: not shown as a Gallery portrait, still a face.
        ManagedPortraitAsset.objects.update(status='ACTIVE', deleted_at=None, hidden_at=1)
        self.assertEqual(self.states(urls[0])[0]['state'], 'face')

    def test_a_refused_face_says_why_and_a_retry_registers_it_on_the_next_generation(self):
        image = face_variant(24)
        sha = hashlib.sha256(image).hexdigest()
        ref = self.upload(image)
        url = '/api/media/' + self.key(ref)
        patcher = self.refuse_creates()
        try:
            self.assertEqual(self.run_worker(self.enqueue([ref])).status, 'succeeded')
            self.assertTrue(self.submitted_refs()[0].startswith('data:image/'), 'sent as a plain image')
            [state] = self.states(url)
            self.assertEqual((state['state'], state['retry'], state['portrait']), ('refused', True, None))
            self.assertEqual(state['message'], "This face couldn't be prepared as a portrait, so it is sent as a plain image, which Seedance "
                             'may refuse for a real face. Try again or use a different image.')
            receipt = json.dumps(ManagedPortraitAsset.objects.get(status='FAILED').receipt)
            self.assertIn('asset-20261203-abc', receipt, "support keeps the provider's text in the failed row's receipt")
            self.assertEqual(self.listing()['portraits'], [], 'a refused automatic face is not a Gallery card')

            response = self.client.post('/api/portraits/references/retry', {'reference': url}, content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['reference']['state'], 'face')
            scan = ReferenceFaceScan.objects.get(pk=sha)
            self.assertEqual((scan.has_face, scan.forced), (True, None))
            creates = asset_calls(self.fake, 'CreateAsset')
            # Refused again: it goes on as a plain image as before (never a failed or charged generation) and says so again.
            self.assertEqual(self.run_worker(self.enqueue([self.upload(image)])).status, 'succeeded')
            self.assertEqual(asset_calls(self.fake, 'CreateAsset'), creates + 1, 'the retry asked the portrait service again')
            self.assertEqual(self.states(url)[0]['state'], 'refused')
            # Neither the lookup nor the retry ever carries the provider's text.
            for answer in (self.client.get('/api/portraits/references?ref=' + url).content,
                           self.client.post('/api/portraits/references/retry', {'reference': url}, content_type='application/json').content):
                for raw in ('BytePlus', 'asset-20261203-abc', 'group-xyz', 'no face found', 'Request id', '0217962487528042504cb05148e9a08c'):
                    self.assertNotIn(raw.encode(), answer)
        finally:
            patcher.stop()
        self.client.post('/api/portraits/references/retry', {'reference': url}, content_type='application/json')
        row = self.run_worker(self.enqueue([ref]))
        self.assertEqual(row.status, 'succeeded', row.error)
        portrait = ManagedPortraitAsset.objects.get(status='ACTIVE')
        self.assertEqual(self.submitted_refs(), ['asset://' + portrait.byteplus_asset_id], 'accepted this time: sent as a portrait')
        self.assertEqual(self.states(url)[0]['state'], 'portrait')

    def test_a_content_check_refusal_names_the_content_check(self):
        image = face_variant(25)
        sha = hashlib.sha256(image).hexdigest()
        ref = self.upload(image)
        ReferenceFaceScan.objects.create(content_sha256=sha, has_face=False, faces=1, detector_version='yunet-2023mar-v1', scanned_at=1,
                                         forced=managed_pool.REFUSED)
        ManagedPortraitAsset.objects.create(id=uuid.uuid4(), content_sha256=sha, source_key=self.key(ref), status='FAILED',
                                            error_code='moderation_rejected', receipt={}, created_at=1, updated_at=1, last_used_at=1)
        [state] = self.states('/api/media/' + self.key(ref))
        self.assertEqual(state['state'], 'refused')
        self.assertTrue(state['message'].endswith('Reason: it did not pass the content check.'), state['message'])
        # Any other code gets our generic words, and the provider's text never reaches the lookup or the retry.
        url = '/api/media/' + self.key(ref)
        for code in ('provider_rejected', 'InvalidParameter.ImageInvalid', 'moderation_rejected.extra'):
            ManagedPortraitAsset.objects.update(error_code=code, receipt={'lastError': {'message': self.RAW}})
            ReferenceFaceScan.objects.filter(pk=sha).update(has_face=False, forced=managed_pool.REFUSED)
            lookup = self.client.get('/api/portraits/references?ref=' + url)
            self.assertTrue(lookup.json()['references'][0]['message'].endswith(' Try again or use a different image.'), code)
            retry = self.client.post('/api/portraits/references/retry', {'reference': url}, content_type='application/json')
            for answer in (lookup.content, retry.content):
                for raw in ('BytePlus', 'asset-20261203-abc', 'group-xyz', 'no face found', 'Request id', '0217962487528042504cb05148e9a08c'):
                    self.assertNotIn(raw.encode(), answer, code)

    def test_an_image_whose_content_is_not_known_here_is_settled(self):
        """A generated or library image used as a reference has no upload hash: nothing to wait for, so the composer stops asking."""
        [state] = self.states('/api/media/generated/never-scanned.png')
        self.assertEqual((state['state'], state['portrait'], state['message'], state['retry']), ('untracked', None, None, False))
        [fresh] = self.states('/api/media/' + self.key(self.upload(face_variant(28))))
        self.assertEqual(fresh['state'], 'unknown', 'a known image not scanned yet is still judged by its first generation')

    def test_retry_leaves_an_image_that_was_never_refused_as_it_is(self):
        image = face_variant(26)
        sha = hashlib.sha256(image).hexdigest()
        ref = self.upload(image)
        managed_pool.force_face(sha, 'upload')
        url = '/api/media/' + self.key(ref)
        response = self.client.post('/api/portraits/references/retry', {'reference': url}, content_type='application/json')
        self.assertEqual((response.status_code, response.json()['reference']['state']), (200, 'face'))
        self.assertEqual(ReferenceFaceScan.objects.get(pk=sha).forced, 'upload')
        missing = self.client.post('/api/portraits/references/retry', {'reference': '/api/media/uploads/image-reference/nope'},
                                   content_type='application/json')
        self.assertEqual(missing.status_code, 404)

    def test_a_failed_gallery_upload_of_the_same_image_warns_the_reference(self):
        image = face_variant(27)
        self.add(image)
        ManagedPortraitAsset.objects.update(status='FAILED', receipt={'problem': 'Too wide (6400 x 400 px). Crop it closer to the face.'})
        [state] = self.states('/api/media/' + self.key(self.upload(image)))
        self.assertEqual((state['state'], state['message'], state['retry']), ('unusable', 'Too wide (6400 x 400 px). Crop it closer to the face.', False))
        # A live row of the same image (a generation registered it again) wins over the failed Gallery upload, even an older one.
        ManagedPortraitAsset.objects.create(id=uuid.uuid4(), content_sha256=hashlib.sha256(image).hexdigest(), source_key='uploads/image-reference/x',
                                            status='ACTIVE', byteplus_asset_id='asset-live', receipt={}, created_at=1, updated_at=1, last_used_at=1)
        self.assertEqual(self.states('/api/media/' + self.key(self.upload(image)))[0]['state'], 'portrait')

    def test_requests_are_bounded_signed_in_and_follow_the_flag(self):
        self.assertEqual(self.client.get('/api/portraits/references').status_code, 400)
        self.assertEqual(self.client.get('/api/portraits/references?' + '&'.join(['ref=/api/media/x'] * 51)).status_code, 400)
        self.assertEqual(self.client.post('/api/portraits/references/retry', {}, content_type='application/json').status_code, 400)
        with override_settings(VEEVEE_MANAGED_PORTRAITS=False):
            response = self.client.get('/api/portraits/references?ref=/api/media/x')
            self.assertEqual((response.status_code, response.json()['error']), (404, 'PORTRAITS_DISABLED'))
        self.client.cookies.clear()
        self.assertEqual(self.client.get('/api/portraits/references?ref=/api/media/x').status_code, 401)
        self.assertEqual(Generation.objects.count(), 0)
