# Automatic portraits (managed BytePlus pool) - rollout and rollback

What runs in production is recorded in `status.md`; automatic video portraits (below) are verified locally only.
Every production step below needs explicit owner approval.

## What changes for artists
- A reference image with a face (local YuNet detector, fails closed) is registered as a BytePlus asset
  automatically and submitted as `asset://…`. Images without a face stay inline. A reference video with a face
  gets the same treatment (below).
- Identical images share one asset (content SHA-256). Assets in use by a queued/running generation
  are pinned and never expired or evicted. Unused assets expire after `portraitAssetTtlHours` (4).
- When the pool is full the least recently used unpinned asset is evicted; if everything is pinned
  the job waits (`PORTRAIT_WAITING`, card shows the reason) up to `portraitQueueWaitMinutes` (15),
  then fails **without any paid submission** ("Portrait storage stayed busy"). Time an asset spends processing at
  BytePlus counts only against its own processing limit, and the wait limit starts again when that wait ends.
- A reference image missing from storage (`MediaNotFoundError`) fails the job at once, not charged
  (`PORTRAIT_REFERENCE_MISSING`). Any other preparation error is logged with its traceback and retried every 15 s for
  up to `executor.PORTRAIT_ERROR_RETRY_MS` (2 minutes) from the first error of the current streak, then fails, not
  charged (`PORTRAIT_ERROR`), never with the "busy" text. The streak is kept in an `AppSetting` row
  (`portraitPrepareErrorSince:<id>`), so the job keeps its place in the slot queue; it ends when preparation works
  again or the job finishes, and the janitor drops rows of jobs no longer queued. Regression tests:
  `apps/assets/test_portrait_prepare_errors.py`.
- ACTIVE assets are re-confirmed with BytePlus (unbilled GetAsset) at most 60 s before a submission,
  and after any failed job; a vanished asset is registered again automatically.
- The Portrait Gallery (v2) is one shared, flat grid: artists upload one or many images or short videos (they are
  prompt-ready after a short preparation), rename, delete (anyone may delete), select several and add them to
  a prompt. Faces found automatically in prompt references appear there while their asset is live and
  disappear when it expires or is deleted. Uploads are pool assets too: unused ones expire after the TTL.
  Users never see groups, asset ids, slots or the word BytePlus. The old manual portrait routes
  (`/api/assets/portraits*`) answer 410 `PORTRAITS_ARE_AUTOMATIC` on every method.
- The composer judges each attached image by its bytes, as the generation worker does (`GET /api/portraits/references`,
  up to 50 `ref` values; `apps/assets/managed_views.py`). An image already in the pool shows the portrait badge even when
  its Gallery card points at another upload of the same file (another artist's, or an earlier one of yours); for
  Seedance video a face the pool has seen also shows the badge, since the next generation sends it as a portrait. An
  image is judged by its first generation, so a never-used face has no badge until then. A face BytePlus refused
  (`forced = provider_refused_asset`, sent inline) shows a warning badge and a line under the strip in our own words:
  "it did not pass the content check" for `moderation_rejected`, otherwise "Try again or use a different image."
  BytePlus's text stays only in the failed row's receipt (`lastError`). Try again (`POST /api/portraits/references/retry`) clears the refusal so the next generation asks
  BytePlus again, and a second refusal again goes inline (never a failed or charged job). An image whose Gallery
  upload failed shows that card's reason. The badge says "sent as a portrait" only for Seedance video; elsewhere it
  says "From the Portrait Gallery". An image whose content the API cannot know without reading it (no finished upload
  and no portrait registered from that key, for example a generated image) answers `untracked`: no badge and no
  polling (`unknown` is kept for a known image not scanned yet). The composer asks again on change, on window focus
  and every 30 s while an answer can still change.
- Gallery video portraits (`media_kind = 'video'`, migration `assets.0007`, additive, defaults to `image`): MP4 or MOV,
  2-30 s, 24-60 fps, each side 300-6000 px, aspect 0.4-2.5, 407,696-8,295,044 pixels, at most 200 MB (BytePlus
  "Add real-human assets to asset library"; `apps/assets/video_limits.py`). The browser checks duration and size
  before uploading. Once a queued clip is first in line, and before it can take a slot (or evict a portrait), the
  scheduler's upload pass probes the stored clip with ffprobe and makes its card frame (`thumbs/poster/<key>.webp`)
  with ffmpeg, never in the `POST /api/portraits` request. A clip that breaks a limit, or whose first frame cannot be
  read, becomes an unusable card with the reason; the card shows a frame only once it exists. The stored master is
  registered as an `AssetType: Video` asset without being read or re-encoded; processing may take longer
  (`VIDEO_PROCESSING_LIMIT_MS`, 15 min). A reference video that is a Gallery video portrait is sent to Seedance as
  `asset://<id>` (registered again if it expired, matched by content to the asset the job pinned), never as a URL;
  a job that references a clip the Gallery marked unusable fails before admission and is not charged. A Gallery clip
  is refused as an image reference, a frame or an upscale source.
  `assets.0007` brings `django_migrations` to 81 rows (`MIGRATION_ROWS` accepts 80 and 81). A pre-0007 build does
  **not** understand video rows: it would show them as broken image cards, let them be added to a prompt as image
  references (the generation then fails) and its scheduler would read a queued clip into memory and register it as an
  Image asset. Its launcher also refuses 81 rows. Before rolling the code back past this change: with this build
  still running, delete every video portrait from the Gallery and wait until none is left outside `DELETED`
  (`ManagedPortraitAsset.objects.filter(media_kind='video').exclude(status='DELETED')` is empty; a held one goes once
  its generation finishes), then `python manage.py migrate assets 0006` (owner DSN; 81 → 80 rows).
- Reference videos with a face are portraits too (Seedance models that take reference videos only; `apps/assets/video_faces.py`,
  called from `portrait_prepare`). A reference video that is not already a Gallery clip is checked once, the first time a
  generation needs it: its content hash comes from the upload record (or the stored object is hashed), a clip over 200 MB is
  skipped, the clip is probed with ffprobe against the Gallery video limits above, and five frames spread across it (10 to 85 % of its
  length, at most 960 px) are read with ffmpeg and given to the same YuNet detector. One face in any frame makes it a
  portrait: it is registered as an `AssetType: Video` asset through the same pipeline as a Gallery clip (same processing
  limit, pin, TTL, eviction, `PORTRAIT_WAITING`), sent to Seedance as `asset://<id>`, and shown in the Gallery as a video
  card named "Face from ..." (`origin = 'reference'`, its card frame made on the spot, and again on its next use if that failed) while its asset is live. Identical
  clips share one asset, also with a clip uploaded by hand to the Gallery. The answer is cached by content in
  `reference_face_scans` (detector version `yunet-2023mar-v1+video-v1`); a clip that has a live asset is not scanned again.
  A clip with no face, outside the video limits (length, size, frame rate, shape, 200 MB) or that ffprobe cannot read keeps
  going as a plain URL, is not in the Gallery, and costs nothing extra and fails no job. A scan error (a frame that cannot
  be read, a detector failure) counts as a face, like images, and is not cached as an answer. While ffmpeg is busy with
  another clip the job waits a moment and looks again instead of guessing. If BytePlus refuses the clip as an asset
  (when it is created or while it is processed) or has not finished processing within the video processing limit, it is marked `provider_refused_asset` and goes as a URL from then on. A Gallery clip (also one registered
  again after it expired) fails clearly instead (not charged). A face the detector misses in a video is not
  learned from a Seedance rejection (that learning covers images only). Output (generated) videos are not affected.
- Pool slots are handed out strictly first come first served: the oldest waiting generation or queued
  upload gets the next free (or evictable) slot; everyone else waits behind it. A generation keeps its place
  while it evicts (the slot it frees comes back to it) and while some of its faces are shared or already
  registered, until every face has a slot.
- A generation waiting behind someone else lets go of the ACTIVE assets only it holds, so the first in line can
  evict them (two jobs with several faces each would otherwise each hold part of a full pool and wait for each
  other until both time out). The first in line keeps its pins. Each pass claims and pins every face again under
  the pool lock, and a job is submitted only after a pass in which all of them were ready, so it never submits
  with an unpinned asset. The cost is an unbilled CreateAsset when a released face was evicted meanwhile.
- A face the detector misses never traps an artist: when Seedance refuses an inline reference as a real
  person (at creation or asynchronously), the image bytes are remembered as a face and the failure says so;
  **Retry** then registers it and sends `asset://`. There is no automatic resubmission (the paid claim stays
  one-shot). Uploading the same image to the Gallery has the same effect.
- A slot waiter's place in line is when it started waiting for a slot (not for processing); the overall
  wait limit counts from its first wait and starts again after each wait for processing. No second eviction starts while an earlier delete is
  unresolved (DELETING or UNCERTAIN), so a failing DeleteAsset cannot empty the pool.
- An UNCERTAIN registration that the janitor later finds Active at BytePlus starts its TTL then, like any other
  registration, so it expires when unused. An unpinned ACTIVE row that has no expiry (one reconciled before that
  fix) expires once its last use is older than the TTL.
- A job leaves the slot queue after every pass in which none of its faces still waits for a slot, also when the pass
  stops early because the frame extractor is busy or preparation fails.
- When BytePlus reports a full quota the pool takes what it had accepted as its size (0 when the quota is
  used elsewhere) and starts no registration for 60 s; after that one registration probes again.
- Processing is timed from the start of registration (3 minutes, 15 for video), not from the upload. A timed-out or
  failed asset that a generation still pins is not deleted: that generation fails (not charged; a timeout says the
  portrait was still processing) and the asset is deleted once nothing holds it.
- Old references (a `#bp_asset_id=` marker on an image) are pooled by their bytes and never checked at
  BytePlus; a bare `asset://` link is refused at enqueue ("@imgN is an old portrait link that no longer exists").
- The detector can take a non-human image (an animal, a sketch, tiny figures) for a face. When BytePlus
  definitively refuses to register such an image (4xx, not quota) the image is remembered as
  `provider_refused_asset` and the generation continues with it inline. Faces from Gallery uploads or learned
  from a Seedance rejection keep failing clearly. A Seedance privacy rejection cannot turn a refused image back
  into a face (no ping-pong; its failure shows the usual face copy without a Retry promise); only an explicit
  Gallery upload of the same image does.
- Admin → Limits → Portrait storage: TTL hours (1–72), pool size, longest wait.

## Pieces
| Piece | Where |
|---|---|
| Migration 0005 (5 new tables, grants to existing roles) | `apps/assets/migrations/0005_managed_portraits.py` |
| Migration 0006 (additive columns: asset `name`, `origin`, `hidden_at`, QUEUED status; scan `forced`) | `apps/assets/migrations/0006_portrait_gallery.py` |
| Pool (adopts the group `veevee-portraits` by name), first-come-first-served claim, janitor, upload processing | `apps/assets/managed_pool.py` |
| Gallery API | `apps/assets/managed_views.py` |
| Missed-face learning | `portrait_prepare.learn_from_rejection`, called from `executor.execute_admitted` and `poller` |
| One-off cleanup of the old BytePlus portraits | `python manage.py portraits_cutover` |
| Reference video face scan (sampled frames, cache by content) | `apps/assets/video_faces.py` |
| Worker preparation before admission | `apps/generation/services/portrait_prepare.py`, `executor._prepare_portraits` |
| Scheduler: janitor (60 s) and upload/delete processing (3 s, one upload at a time) | `apps/workers/scheduler.py` (only when the flag is on) |
| Routes | `GET/POST /api/portraits`, `PATCH /api/portraits/<id>`, `POST /api/portraits/delete`, `GET /api/portraits/references`, `POST /api/portraits/references/retry`, `GET/POST /api/admin/portrait-settings` (all pass the gateway's general rule; Django enforces sessions and admin) |
| Flag | `VEEVEE_MANAGED_PORTRAITS=1` (default off). The launcher passes it to API, generation and scheduler only |
| Worker credentials | generation + scheduler need `GOAL4_PREVIEW_PORTRAIT_CONFIGURATION` (same value as the API's); with the flag on and no credentials they refuse to start |
| Rollback | `python manage.py managed_portraits_rollback` (also deletes the pool group) |

## Preconditions (all required)
1. Release gate **and** rehearsal pass records for the exact commit
   (`scripts/release/release_gate.sh`, `rehearse_local.sh` - the rehearsal applies the
   migration as the owner and runs the pool with the real database roles).
2. The generation worker is on the versioned image (done 2026-10-15, `a3b5d12`).
3. Owner decision on the existing remote assets (59 Active + 51 archived): the pool needs free
   BytePlus slots (`QuotaSharedPoolExceeded` since 2026-10-13 18:21 IST). The approved plan is to
   clean them at rollout together with the old internal portrait state.
4. An idle moment (no queued/running jobs).

## Rollout order
1. Deploy the new image to every service with the flag **off** (behaviour identical to today; the old
   portrait routes keep working). Check the launcher preflight accepts 60, 61 and 62 migration rows
   (`MIGRATION_ROWS` in `backend/deploy/legacy_config.py`).
2. **Migration** (owner DSN, one-off): `python manage.py migrate --noinput` → `django_migrations`
   goes 60 → 62 (`assets.0005_managed_portraits`, `assets.0006_portrait_gallery`; 0006 only adds
   columns). From here the **old launchers cannot start** (they assert 60 rows). Rolling a service back
   to an old launcher now requires the rollback below first.
3. Add `GOAL4_PREVIEW_PORTRAIT_CONFIGURATION` to the generation worker and scheduler (reference
   the API's variable; never printed).
4. **Clean the old BytePlus portraits** (owner decision 2026-10-16: the old gallery starts empty):
   `python manage.py portraits_cutover` (dry run, default) lists every AIGC group and asset in the account
   except the pool group and prints the counts and per-group asset counts (it names ids: run it privately).
   The owner reviews the counts, then
   `python manage.py portraits_cutover --apply --expect-assets N --expect-groups M` (N, M from the dry
   run; it refuses on any difference, deletes every asset then every group, treats NotFound as done, then
   marks every `portrait_assets` row `Retired`, keeping the rows because old generations and media grants
   refer to their image URLs). Safe to re-run; it never touches the pool group, ignores groups whose Status is
   Deleted, and never deletes an asset whose group is missing or not listed (it reports those by id).
5. Set `VEEVEE_MANAGED_PORTRAITS=1` on API, generation worker and scheduler; redeploy API → generation
   (idle) → scheduler. With the flag on, the old portrait lifecycle (`apps/assets/portrait_lifecycle.enabled()`)
   stays off and `enqueue` skips the old portrait reference check.
6. Deploy the frontend (Portrait Gallery v2) with the Vercel CLI.
6a. Concurrency: 8 running jobs per user (`admission.PER_USER_MAX`; production `settings.maxConcurrentJobs` = 8
   since 2026-10-17) and 8 running videos overall (`MAX_CONCURRENT['video']`). BytePlus runs at most 3 tasks per
   Seedance model on an Individual account (10 Enterprise) and silently queues the rest, so admission also caps
   each BytePlus Seedance model (2.5, 2.0, 2.0 fast) at Admin -> Limits -> "Seedance tasks per model" (default 3).
   Jobs over it stay queued here, first come first served, with "Waiting for a free <model> slot" on the card.
7. Verify: startup logs pass preflight; `GET /api/portraits` → `enabled: true`; the old routes answer
   410; one owner-approved Seedance face job (paid canary) → asset ACTIVE, `asset://` in the receipt,
   MOV master; a Gallery upload goes waiting/preparing → ready; janitor and upload steps run (scheduler
   log); the admin portrait-storage card renders.

## Rollback
- **Flag only** (fast, keeps the schema): set `VEEVEE_MANAGED_PORTRAITS=0` (or remove it) on the
  three services and redeploy. Face references go inline again as before, and the composer's attachment
  menu hides Portrait Gallery (it follows `enabled` from `GET /api/portraits`). The old portraits **cannot
  come back**: the cutover deleted them at BytePlus (their rows stay as `Retired`).
- **To an old launcher** (needs a history without the portrait migrations):
  1. Flag off on every service (above); wait until no queued/running generation holds a pin (the command
     itself releases pins of finished or deleted generations and uploads' own pins, and reports them).
  2. Report: `python manage.py managed_portraits_rollback` (owner DSN, flag off in that process).
  3. `python manage.py managed_portraits_rollback --delete-remote --confirm` - deletes every asset in
     Veevee's own pool group at BytePlus **and then the pool group** (irreversible; owner approval), then
     migrates `assets` back to `0004` (reverses 0007, 0006 and 0005; drops only the five pool tables) and
     verifies the three migration rows are gone (`django_migrations` drops by 3, 81 → 78 on this release). The
     launcher you roll back to must accept the remaining count (`MIGRATION_ROWS`).
  4. Roll the services back per `release-runbook.md`.
  Generations, media, ledger rows and all other tables are untouched.

## Local verification (2026-10-14)
- Backend suite in the production image; frontend suite, lint and build (see status.md).
- `local/smoke.py` through the frontend: images, Seedance draft→final MOV, ZIP, managed portrait
  (face upload → asset → video, Gallery, 410), real depth map on the local GPU worker.
- `local/ui_check.mjs`: Gallery and Admin card render, no console errors.
- Scenario tests (`apps/assets/test_managed_pool.py`): sharing, eviction, pinning, wait limit,
  quota, uncertain reconcile, janitor expiry, Gallery delete, draft→final re-register, remote
  drift, group recreation, failed-job re-verification, rollback command.

## Local verification of the waiting fixes (2026-12-02)
- `apps/assets/test_portrait_pool_waiting.py`: an unused, unexpired portrait is evicted for a waiting job; a reconciled
  UNCERTAIN registration expires after the TTL; a job with a shared face keeps its place; the slot a job frees by evicting
  comes back to it (a Gallery upload does not take it); two jobs that each get their first face at once both finish,
  submitting only pinned assets; only a job behind someone else releases its unshared ACTIVE pins; an unpinned ACTIVE
  row without an expiry expires once its last use is older than the TTL (a pinned or recently used one does not); a job
  that no longer waits for a slot leaves the line when the frame extractor is busy or preparation fails. No migration.

## Local verification of reference portrait status (2026-12-03)
- Production (read-only, 2026-12-03): a face sheet showed no badge although it was sent as `asset://`, because another
  artist's upload of the identical file had registered the portrait and the badge matched the Gallery card's URL.
- `apps/assets/test_portrait_reference_status.py`: that case, per-reference answers in order, expired and Gallery-deleted
  faces, a refusal in curated words (never the provider's text), an untracked image, and a retry that registers on the next generation, a content-check
  refusal, a failed Gallery upload, bounds, sign-in and the flag. `tests/browser/portrait-reference-status.spec.mjs`
  drives the composer through the badge, the refusal line and Try again. No migration.

## Local verification of automatic video portraits (2026-11-02)
- `apps/assets/test_auto_video_portraits.py` runs real ffmpeg, ffprobe and YuNet on generated clips: a face clip is sent as
  `asset://` and listed as a reference video card (a face image is the control); no-face, too-short, refused-by-BytePlus
  and busy-extractor clips; identical clips (and a Gallery upload of the same bytes) share one asset; the scan is cached by
  content; scan errors fail closed; a full pool shows `PORTRAIT_WAITING` with nothing submitted. No migration.
- Rolling back past this change needs nothing special: the older build already understands video rows (the Gallery
  shows an automatic clip as a card) and simply sends reference videos as URLs again.

## Local verification of v2 (2026-10-16)
- Scenario tests: `apps/assets/test_portrait_gallery.py` (Gallery API, first come first served between
  two waiters and an upload, group adoption by name incl. a duplicate-create race, janitor recovery,
  missed-face learning at creation and asynchronously with a Retry through `asset://`, 410 on every old
  route, upgrade from 0005), `apps/assets/test_portraits_cutover.py` (dry run, exact-count apply,
  idempotence, pool group untouched), `deploy/test_portrait_gallery_routes.py` (gateway, migration counts).
- Fake providers (`backend/testsupport`): Seedance refuses inline images with configured SHA-256s as a
  real person (`reject_image_sha256`, `reject_mode` `create` | `async`; also `POST /control` on the local
  fake provider server); `DeleteAssetGroup`; `ListAssetGroups` name filter and pagination.
