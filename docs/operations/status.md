# Veevee stabilization - status

Spec: `Veevee_stabilization_revised_agent_plan.md` (P0–P6). Branch `stabilization/2026-10-13`
(worktree `../veevee-stabilization`, from `d9ef939`). The pre-existing uncommitted tree is preserved
unchanged in the owner's checkout and snapshotted as local branch `wip/django-consolidation-2026-10-13`
(`2791f02`). Private artifacts (backups, launcher bytes, env value hashes) live in the owner's private
root `…/goal4-private/stabilization-2026-10-13/` (0700/0600, FileVault on) - never in Git.

**The GitHub repository is public.** Nothing in this file or any commit may contain secrets,
connection strings or private hostnames. Local commits are not pushed without owner approval.

**Testing rule (owner, 2026-10-13):** every stability check and every change is tested locally or on a
preview build first. Production only receives a release after it has passed there and the owner approves.

Legend: PASS · FAIL · NOT VERIFIED · PENDING (not started) · BLOCKED (needs owner approval)

## Not deployed yet - ByteDance pricing reconciliation (branch `fm/veevee-bytedance-pricing-audit`)

The 2026-12-03 cross-check against the BytePlus bill export and price pages fixed how ByteDance jobs are costed. The
design is in `../architecture/pricing.md`. The changes:

- ByteDance rates are now a dated table, `provider_rates`.
- Users are charged the provider cost plus a per-model margin, currently 0%.
- Every job records how certain its billing is.
- A scheduler pass settles unconfirmed Seedance failures from ModelArk's task records.
- Deleted jobs keep their cost.

Notable corrections:

- Seedance 2.5 1080p is priced at $11.70/$7.00 per million tokens. It had been priced at the 720p rates.
- Seedance 2.0 is priced by tokens, with no audio surcharge.
- Seedance 2.0 Mini runs as `dreamina-seedance-2-0-mini-260615`.
- Seedream 5.5 outputs are priced by pixel tier.
- Failed jobs that BytePlus did not bill are recorded at $0.

Migrations `admin_dashboard.0004` and `generation.0015` are additive. They are safe with old and new code running side
by side.

Release order:

1. Run the migrations.
2. Deploy api, generation, scheduler, mcp and agent. Note the epoch ms at which the new generation worker went live.
3. Deploy the frontend.
4. Run `manage.py reconcile_generation_costs --before <that epoch ms>` as a dry run, and have the owner review the
   summary, which prints the cutoff it used.
5. Run it again with the same `--before` and `--apply`.

Correction to the 2026-10-28 release entry below: production api and generation run with `VEEVEE_OMNIHUMAN=1`. OmniHuman
cost now comes from the rate table at 7 cents per output second, the BytePlus list price
(https://www.byteplus.com/en/product/OmniHuman). No admin price row is needed.

## Not deployed yet - missing-media marker (branch `fm/veevee-missing-sept-media`)

`generations.media_missing_at` (migration `generation.0014`, additive), the "File missing" card tile and the
`mark_media_missing` command are verified locally only. The 36 unrecoverable generations of 2026-09-21/22 are **not**
marked in production; running the command there needs owner approval. Details and procedure: `missing-media.md`.

## Not deployed yet - Vertex AI switch (branch `fm/veevee-vertex-switch`)

On 2026-11-25 Google paused the Gemini API for the billing account after its monthly spend cap was reached, so every
Gemini call fails with `RESOURCE_EXHAUSTED`. Vertex AI is the production target from here on. This branch adds `GOOGLE_GENAI_BACKEND=vertex`,
which moves every Gemini call except Gemini Omni video to Vertex AI. It authenticates with the Application Default
Credentials every service already holds (`GCP_ADC_JSON`), impersonating a Vertex-only service account named by
`GOOGLE_VERTEX_IMPERSONATE_SA`; the IAM grants for that are in place. `providers/vertex-ai.md` lists the variables,
which Railway services need them (the switch on all six; the impersonation target and region on api, generation and
agent only, never mcp), the model changes and the limits.

With the switch unset, behavior is unchanged. Offline tests pass, and no live Vertex call has been made. Deploying it,
setting the Railway variables and the canary calls each need owner approval.

## Production incident 2026-11-09 - database TLS certificate renewal

At 03:59:07 UTC the Green Postgres server certificate expired. The database stayed running and its
volume remained mounted, but clients using the pinned CA and `sslmode=verify-full` rejected new
connections. Public `/api/health` returned 503 with Django ready and database unavailable, so existing
projects appeared missing. Read-only checks found the data intact: 21 users, 22 projects, 66 folders,
9,134 generations, 106 assets and 28 boards. This was not a database-image replacement or detached
volume: Postgres still used its October 10 deployment and pinned image.

The owner approved an emergency hotfix and a new certificate authority. Before changing TLS, fresh
custom-format logical backups of all four databases and globals without role passwords were streamed
privately and verified with `pg_restore --list`; hashes and receipts remain in the private incident
report. Railway had no volume backups or schedules and rejected a manual snapshot because the Hobby
workspace requires Pro for that feature. No backup was restored and no data migration ran.

A new private CA (10 years) and server leaf (5 years) were generated with the original SANs. The CA
private key is stored only in private owner/task storage, off the database server. Old TLS files were
retained with an expiry suffix; new files preserve ownership and mode 0600. A configuration reload
loaded the new certificate without restarting Postgres. The served chain and server-key match were
verified. Only `ca_base64` changed inside each app's existing configuration; all other fields were
checked unchanged. Full TLS verification remains enabled. The new CA PEM SHA-256 is
`2779319ac43d325d695cbda0a53256dbde69d681c6b4719b217c2b82ec1e38bb`.

Five services use their exact deployed `dbd9fbd8` source plus the CA pin (`3e4edc455fe416a4ed2445386e72f804eddd521e`);
the agent uses its deployed `490aa942` plus the pin (`7d36ab1accc27528847823efcbae37830245110b`). No other
backend source changed. Every staged backend was compared byte-for-byte to its base, and every upload
included `backend/config`. API/MCP retained their existing zero-overlap setting. Previous deployment
IDs and service settings were recorded privately before deploying, and the API was deployed first.

Docker was unavailable. Under the explicit incident-only emergency exception, the normal release gate
and rehearsal were replaced by the staging comparisons, rollback records, API-first live health
check, and all 40 `backend/deploy` tests run directly on disposable local PostgreSQL 18.4 with an
allowlisted environment and mock providers/storage. All passed; this is not a production-image gate
or full restore rehearsal. The normal gate remains required for subsequent releases.

Public health recovered at 08:48:34 UTC: HTTP 200, Django ready, database ready. Immediately afterwards,
all six main-table counts still matched the before-repair counts above. All six replacement application deployments completed successfully by 08:53 UTC:

| Service | New deployment | Source |
|---|---|---|
| green-django-api | `8ea64e5c-160e-4989-b892-b62ae7617b9e` | `3e4edc455fe4` |
| green-django-generation | `9dd55b74-f802-4f53-accb-2c7ea6d75a25` | `3e4edc455fe4` |
| green-django-export | `1aa90ab9-312e-448c-ba0a-5aa41e4463f4` | `3e4edc455fe4` |
| green-django-scheduler | `598b153f-e282-492b-a6e9-f7f0a45da46b` | `3e4edc455fe4` |
| green-django-mcp | `b28adac0-1337-4f74-88d7-8703379f2300` | `3e4edc455fe4` |
| green-django-agent | `700f7ecc-e733-4e54-8956-847ce6f657de` | `7d36ab1accc2` |

Final read-only verification again matched every count above and all 99 migration-history rows.
All six deployment log samples had no traceback, TLS-expiry, CA-pin-mismatch or database connection
error markers; the bounded Postgres log check after the last rollout had no new TLS-expiry errors.
There were 12 TLS 1.3 connections. Public health stayed 200, maintenance stayed off and signed-out
folders returned 401. No signed-in user check or paid-provider canary was performed. Certificate-expiry
alerting/renewal ownership and an isolated full restore rehearsal remain follow-up recommendations.

The historical agent preparation notes below are superseded by these live deployment receipts.

## Not deployed yet - Agents tab agent worker (branch `fm/veevee-agents-p1-worker`)

The Agents tab's durable runs (`docs/architecture/agent-access.md`, Agents tab runs) add a sixth Railway component,
`agent`: `python -m deploy.entrypoint agent` runs `agent_worker --interval 1 --concurrency N`. No Railway service
exists for it yet; it is created at the Saturday 2026-11-07 deploy, with owner approval, from the same image as the
other services. It needs:

- the API's database role and the API's configuration, filtered by `deploy/legacy_config.py` (`_agent`):
  `GOOGLE_API_KEY` is its only provider key; no BytePlus, Kling or Magnific keys, portrait or Web Push settings,
  ingress secret or `PORT` (it serves no HTTP);
- its own `MCP_QUOTE_SECRET` (32+ characters; it signs and checks quotes in-process);
- optional `VEEVEE_AGENT_WORKER_SLOTS` (1 to 8, default 4): runs advanced at once per replica; the admin
  `agentMaxConcurrentRuns` limit (at most 8 global slot leases) caps all replicas together.

The scheduler gains the `agent_runs` pass (re-queues a `running` run whose heartbeat is older than 60 s), so the
scheduler deploys with it. The new run endpoints (`/api/agent-conversations/<id>/runs...`) ship with the API; starting
a run and approving a quote open in the gateway only with its paid routes on. Runs obey the Agents tab admin limits,
`agentsEnabled` included (a global `0` pauses every run at its next step boundary and refuses new runs; unset is
admins only); see agent-access.md, Who may connect. No migration: the run tables come
from `agents.0005_agent_runs` (#150). The Agents tab UI sends every message to a run (the synchronous
`POST .../messages` path is removed), so the tab needs this worker deployed with the API.

## Not deployed yet - OpenAI GPT Image 2.6 (branch `fm/veevee-openai-image-2-6`)

GPT Image 2.6 Sunburst and Flare use the documented model strings `gpt-image-2.6-sunburst` and
`gpt-image-2.6-flare`. OpenAI publishes no dated 2.6 snapshots (official model pages read 2026-11-12).
Both share the existing `VEEVEE_OPENAI_IMAGE` switch and generation-only `OPENAI_API_KEY` handling below.
The switch remains off by default; unavailable models are hidden from pickers and refused at submission.
No environment change or deployment is included. Enabling the switch requires owner approval.

The existing Images API generation/edit path requests one lossless PNG, with quality low, medium, high,
xhigh or max (default high) and opaque or transparent background (default opaque). 2.6 offers the same ten
aspect ratios and 1K/2K/4K resolution tiers as 2.5, from the registry's shared size table (OpenAI's image generation
guide, read 2026-11-16, accepts any WIDTHxHEIGHT within its limits; the generate reference names only 2.5 for that
rule). Owner-approved live check, 2026-11-16: two `gpt-image-2.6-sunburst` generations at quality low were accepted
(HTTP 200, image returned) at 1280x720 (12 input / 446 output tokens) and 3808x1632 (12 input / 971 output tokens).
The paid guard pins the model string, size and output options; reference conversion and the worker deadline use the existing OpenAI path.

Admin rows for each 2.6 model use the published per-million-token rates: $5 text input, $8 image input,
$30 image output. The enqueue estimate uses the existing placeholder high-square base, scaled by pixels and
quality; it is not a published per-image quote. Successful calls reconcile the charge from returned token usage
and admin rates. Cached rates ($1.25 text, $2 image) are published but are not applied by this direct Images API
integration. No migration. Complexity is omitted (provider default high); exposing it is a possible follow-up.
SVG, animated GIF and markup-guided edits are outside this raster integration. 2.5 behavior is unchanged.
Provider acceptance is claimed only for the two Sunburst sizes above; Flare and other sizes have not been called live.

Sources read 2026-11-12: [Sunburst](https://developers.openai.com/api/docs/models/gpt-image-2.6-sunburst),
[Flare](https://developers.openai.com/api/docs/models/gpt-image-2.6-flare),
[Images API](https://developers.openai.com/api/reference/resources/images/methods/generate),
[image guide](https://developers.openai.com/api/docs/guides/image-generation),
[pricing](https://developers.openai.com/api/docs/pricing).

## Not deployed yet - OpenAI GPT Image 2.5 (branch `fm/veevee-openai-image-2-5`)

GPT Image 2.5 Sunburst and Flare (`gpt-image-2.5-sunburst-2026-09-08`, `gpt-image-2.5-flare-2026-09-08`) are image
models behind `VEEVEE_OPENAI_IMAGE`, off unless `1`. With the switch off they are unavailable in every picker and
refused at submission. Enabling them needs owner approval and:

- `VEEVEE_OPENAI_IMAGE=1` on api and generation;
- `OPENAI_API_KEY` on generation only (`deploy/legacy_config.py` `_openai`; the API, MCP and agent never receive it).

The worker calls `https://api.openai.com/v1/images/generations` (or `/edits` with references) once per job, and the
paid guard pins the snapshot, `n=1`, size, PNG and the job's own quality (low to max, default high) and background
(opaque or transparent), stored in `submission_input`. References other than PNG, JPEG or WebP (HEIC, AVIF, TIFF...)
are sent as PNG; one that cannot be converted fails the job before any request. Each aspect ratio has 1K/2K/4K tiers
with exact sizes in `OPENAI_IMAGE_SIZES` (`apps/generation/model_registry.py`, mirrored in `src/lib/model-registry.js`)
and the picker shows them (for example `2K · 2048x2048`). Only 1K at 1:1, 3:2 and 2:3 are OpenAI's documented sizes;
every other size is computed from OpenAI's documented constraints, not from an OpenAI table. Sizes above 2560x1440
pixels, which OpenAI calls experimental, are marked in the picker. Reference assembly and the request share the
generation worker's 30-minute started-work deadline. The enqueue estimate is the 1024x1024 high row scaled by the
exact size's pixels and by quality; the charge is reconciled from the returned token usage at the admin
per-million-token rows (`GPT Image 2.5 <name> · text input / image input / image output`). No migration.
No live OpenAI call has been made, so provider acceptance is not claimed.

## Production release 2026-11-02 (second) - main `c4c56d23`

Owner-approved release of the combined board PR (#139): every remaining board slice (formats, media, templates, comments and
notifications, facilitation, AI create and sidekicks, find and presenting, drawing and frames, cards, import and export,
admin). The deployed commit is `c4c56d23`, the merge of #139. Its gate (1,825 backend and 1,467 frontend tests) and local
rehearsal passed, including the 81 -> 90 migration on a restored copy with grants checked on every new table. The board AI
colour and image-accuracy fix is not part of it and ships later.

Maintenance was ON from about 16:21 UTC on 2026-11-02 until about 17:33 UTC, longer than planned: after the backup and the
migration every `railway up` was refused ("Your trial has expired") until the owner bought a Railway plan (now hobby), and
the previous images cannot start on schema 90, so maintenance stayed on until the new images were up. Queues were empty
before the backup and the migration.

### Migration and backup evidence

A fresh private backup (`bundle.tar` SHA-256 `7b84bbd34cbd4708ef78b32b0d74d40b953c41d01588b0becbf51c30903cef80`, 20.9 MB,
taken 16:21 UTC) is kept outside Git. Production applied nine migrations (`canvas.0009_work_records` to
`canvas.0017_sidekicks_flows`): 81 -> 90 rows, none pending. `audit_generation_names` gave the same result before and
after. API and worker grants were proven on the restored copy for every new table before the window.

### Deployments

| Service | Deployed (all `c4c56d23`) | Before this release (rollback target) |
|---|---|---|
| api | `0fae110d-a553-4bfd-9e1a-9ff099432025` | `edad096e-04bc-46fe-8977-00b94a79a0e8` |
| generation | `01930db7-afc1-4349-abcf-67bb56ccb3e9` | `23618dcf-be01-484c-a1a4-da501ecb9ba9` |
| export | `96112adc-1afc-4e67-8bf1-f40c7e2fea8e` | `40db4173-f467-435e-9553-6ecba2819168` |
| scheduler | `624ba87a-ab75-4e71-bf74-41ffdaa361b3` | `0f615bde-e7f7-451a-b713-2eac49a8ca93` |
| mcp (`green-django-mcp`) | `baeb4c83-ca27-47d9-bb7f-1957f36838d3` | `5704994b-7936-47ed-8eb5-950c141d1ddc` |
| Vercel | `dpl_69GoY6Gybc595ERhCviiu5SfKj9a` | `dpl_5PXB4LoBfb5KfhmREVkiXGK49WZJ` |

**The previous Railway images accept schema 81 only, so recovery of a Railway service is forward only.** The Vercel
deployment was built before the Railway deploys and promoted on 2026-11-03 at 05:23 UTC, after the new backend had served
real traffic overnight with the previous frontend (200s, no 5xx in about 12 hours of API logs, one start per service, no
crash loop). A frontend rollback is a promotion of the previous deployment.

### Browser push keys

New web push (VAPID) keys were generated locally and piped straight into Railway as `VEEVEE_WEB_PUSH_PUBLIC_KEY`,
`VEEVEE_WEB_PUSH_PRIVATE_KEY` and `VEEVEE_WEB_PUSH_SUBJECT` (`https://www.veevee.ai`) on the API and scheduler only; the
frontend does not read them. They were set before the Railway deploys, and the read-back shows all three present on both
services (names only; no value was printed or stored). Push delivery to a real browser has not been exercised.

### Verification

Before promotion: the deployment's `/api/health` through `vercel curl` (database ready), login page rendered, `/api/folders`
and `/api/v1/boards` 401 through the live API, and the `/mcp` 401 challenge. After promotion: `/api/health` ready and
empty-input login 400 on veevee.ai, www.veevee.ai and aistudio-v1.vercel.app (veevee.ai redirects to www); maintenance
`enabled:false, available:true` on the aliases; `/api/folders`, `/api/v1/boards` and `/api/push-subscription` 401 when
signed out; `POST /mcp` 401 with the `WWW-Authenticate` challenge whose `resource_metadata` names
`https://www.veevee.ai/.well-known/oauth-protected-resource/mcp`, and protected-resource metadata resource
`https://www.veevee.ai/mcp`. The three workers and the MCP service started on the new images. The repository's required
`Vercel - aistudio-v1` context is not reported on `main` commits (Git deploys are off); `frontend`, `backend` and `browser`
passed on `c4c56d23`.

After promotion, a 10 minute watch (a probe every 30 seconds on www.veevee.ai and aistudio-v1.vercel.app) read health 200,
maintenance off and signed-out `/api/folders` 401 every time, and the Railway logs for the same window held no 5xx and no
worker failure (the three 400s are the empty-login probes).

Not done: the signed-in board check and a generation request, which need the owner's account (no paid provider call was
made). Two Nano Banana 2.1 image jobs failed with `provider_error` at 19:11 UTC on 2026-11-02; no other worker failure.

### Old services shut down

With the green stack serving all traffic, the running deployments of the retired `balanced-acceptance` Railway services
(production: Postgres, backend, generation worker; cutover-preview: Postgres and three app services) were removed so they
stop billing compute. Nothing was deleted: services, volumes, environments and backups remain, so both old databases still
hold their data. Deleting those volumes is a separate owner decision.

### Finding F-01 resolved

`VEEVEE_PUBLIC_APP_URL_OVERRIDE=https://www.veevee.ai` is set on the API and MCP services (set on 2026-11-02, after the
first release). The OAuth protected-resource metadata and the MCP challenge now name `https://www.veevee.ai`, no longer a
stale preview host.

## Production release 2026-11-02 - main `7cfe50b1` (deployed as `f24be255`)

Owner-approved release of `main` through `7cfe50b1`: agent access tokens, OAuth 2.1 and spending controls (#117),
the MCP server as a new Railway service (#118), shared generation submission services (#116), board phase 1
(#119 to #131) and MP4/MOV video portraits (#131). Two fixes sit on top of `main` and are in this record's PR, so `main`
gets them: `139eb443` (the Docker context allowlist omitted `backend/apps/canvas/fixtures/*.json`, so three canvas test
modules could not import in the gate image) and `f24be255` (below). **The deployed commit is `f24be255`.** Its gate
(1,561 backend and 1,071 frontend tests) and 114-check rehearsal passed, plus a check that the previous production image
can run the migration with the new source.

**Finding fixed in place: missing table grants.** The first rehearsal on `139eb443` failed: `mcp_auth.0001` (four tables)
and `canvas.0006` (`canvas_board_ai_jobs`) created tables without the guarded `GRANT` block every other new table has, and
production has no default privileges, so the API role got "permission denied for table mcp_tokens" (and admin user delete
and the dashboard answered 500). Both migrations had never been applied anywhere, so the grants went into them (API and
worker roles SELECT/INSERT/UPDATE/DELETE, history writer SELECT, each only when the role exists) with
`mcp_auth/test_grants.py`. Any local or preview database that already applied those two migrations keeps the old version
without grants (harmless locally, where the app connects as owner). Production applied the corrected migrations and the
grants were read back from `pg_class` afterwards.

Maintenance was ON 09:01:26 to 09:12:08 UTC. Queues were empty before the backup and the migration.

### Migration and backup evidence

A fresh read-only backup (bundle SHA-256 `25c62d1f01d2b4e2b8b948adbc8da69b750f8360bfb611848e6e9b4649fda692`, 19.9 MB) is
kept privately outside Git. Production applied 13 migrations (`assets.0007`, `canvas.0002` to `0008`,
`generation.0008` to `0010`, `mcp_auth.0001`, `projects.0002`): 68 -> 81 rows, none pending. `audit_generation_names` gave
the same result before and after. The post-migration script's name-owner equality assertion, carried from the previous
release, tripped (8,290 named, 8,244 owners, 8,243 self-owned); no migration in this set touches those rows, and the audit
is unchanged, so it is recorded as a stale check and not a data change.

### Deployments

| Service | Deployed | Before this release (rollback target) |
|---|---|---|
| api | `f4bc9194-f6e3-447a-9a06-dc0bde805efe` | `249d4a1c-de15-49ae-9097-6c582d8a84da` |
| generation | `23618dcf-be01-484c-a1a4-da501ecb9ba9` | `840ef77d-9766-433c-878b-bd36a4c38a71` |
| export | `40db4173-f467-435e-9553-6ecba2819168` | `b14c4a0d-07ca-41dc-9e68-36ada92c14ab` |
| scheduler | `0f615bde-e7f7-451a-b713-2eac49a8ca93` | `5fcc4e74-d1ad-48f0-a1cc-b6e2799b1042` |
| mcp (new service `green-django-mcp`, `66fc363a-0026-4d7b-9555-4d5b0d151134`) | `e478ee20-7dcd-40e4-a02e-f3287dd69f6c` | none |
| Vercel | `dpl_5PXB4LoBfb5KfhmREVkiXGK49WZJ` | `dpl_GwAqxYBnEoXwLPjMFud4cZ6MLazZ` |

**The previous Railway images accept schema 68 only, so recovery is forward only.** The previous Vercel deployment is
still compatible for a frontend rollback by promotion (it would drop the `/mcp` route).

The MCP service runs `python -m deploy.entrypoint mcp` from the same image tree with the API database role and storage and
no provider credentials (provider environment values in its copy of the preview configuration are placeholders). Its
variables were created from an allowlist of the API's, plus `VEEVEE_MCP=1`, `MCP_MAX_HOLD_SECONDS=45`, `PORT=18083` and a
`MCP_QUOTE_SECRET` generated locally and piped straight into Railway. A new Railway service defaults to the Railpack
builder, which failed (no build plan); setting `dockerfilePath=backend/Dockerfile` on the service instance fixed it (the
builder enum has no DOCKERFILE value, the other services work the same way). It has a Railway domain on target port 18083;
Vercel Production got the server-only `MCP_API_ORIGIN` before the frontend build.

Verified: start commands in each deployment manifest; the frontend deployment's health and an unauthenticated `POST /mcp`
(401 with the `WWW-Authenticate` challenge, through Vercel to the MCP gateway) through `vercel curl` before promotion;
the same 401 and `/api/mcp/me` 401 on www.veevee.ai after; `/api/health` database ready and empty-input login 400 on
veevee.ai, www.veevee.ai and aistudio-v1.vercel.app; the generation, export and scheduler entrypoints running; maintenance
`enabled:false, available:true` and OPTIONS reaching Django on all three origins. An authenticated MCP tool call was not
made (it needs a signed-in user's token).

**Resolved: the public app URL (F-01).** The API and MCP derived the public app URL from `GOAL4_PREVIEW_APP_ORIGIN`, a stale
`aistudio-v1-*.vercel.app` preview deployment. `VEEVEE_PUBLIC_APP_URL_OVERRIDE=https://www.veevee.ai` was set on the API and MCP
services on 2026-11-02 afternoon and the MCP challenge now names `https://www.veevee.ai`.

## Production release 2026-10-28 - 87688a0 (deployed as 15e25c2)

Owner-approved release of `main` `87688a0` (#108 to #114: Next.js 15.5.28, finals keep draft names, library Filters and
day dividers, cancellation of in-progress Seedance and Gemini Omni jobs, admin "Rename to match folder", BytePlus
OmniHuman 2.0 behind its flag, and the pre-deploy fixes). The release gate failed on `87688a0` with one test,
`test_cancellation...test_api_auth_cancel_history_filter_realtime_and_delete`, which passed only when the runner exported
`MOCK_GENERATION=1` (as `scripts/dev/test-db.sh` does). Test-only commit `15e25c2` pins mock mode inside the test; its
gate (1187 backend tests) and 107-check rehearsal passed, and it is what was deployed. Runtime code equals `87688a0`.

Maintenance was ON 05:45:41 to 05:55:02 UTC. Queues were empty before the backup and the migration.

### Migration and backup evidence

A fresh read-only backup (bundle SHA-256 `c56871d19d65c7fd86280d1b6bd8b7aac3f3062c7373ff0a2d2b529e3f51b887`, 19.2 MB)
is kept privately outside Git. The rehearsal migrated its restored copy from 64 to 68 first. Production then applied
`library.0006_generation_naming_fallback`, `generation.0005_generation_name_owner`,
`generation.0006_generation_cancellation_state` and `generation.0007_explicit_folder_name_rename`: 64 -> 68 rows, none
pending. All 8,132 named generations (of 8,140) own their own name reservation. `audit_generation_names` gave the same
result before and after: 0 frozen-export disagreements, 1,273 intended new ZIP leaf changes, and 1,151 legacy
computed-name groups across 3,909 rows (largest 21). These are the pre-permanent-name collisions already handled by
`legacy_name_duplicate` (1,150 / 3,899 on 2026-10-23); permanent names stay unique by index.

### Deployments

| Service | Deployed | Before this release |
|---|---|---|
| api | `45c531f7-0f9f-4896-b3ec-9ef86dedf3a2` | `972195b7-b696-40c6-8ef6-bdabbde5ea64` |
| generation | `f74d088c-3bb1-41bd-8c66-12fdccc319ce` | `c07cc138-50fb-4ca7-b7cd-fc03f6c67e52` |
| export | `b14c4a0d-07ca-41dc-9e68-36ada92c14ab` | `f1e4bebd-dd0a-4a50-8f25-1031e72eb9e2` |
| scheduler | `5fcc4e74-d1ad-48f0-a1cc-b6e2799b1042` | `22aa70ae-53fc-4150-991e-f58f77ddb6a1` |
| Vercel | `dpl_GwAqxYBnEoXwLPjMFud4cZ6MLazZ` | `dpl_9JvoP2HwmADm8pjhygpipS8cxcy6` |

The first scheduler upload (`ebd0a759`) failed in Railway's builder ("build daemon returned an error"). The automatic
rollback to `22aa70ae` (as `9ade647b`) crashed because the old image accepts only 60-64 migration rows; the scheduler
was down about three minutes inside the window until the retried upload succeeded. **The previous Railway images cannot
start against schema 68, so recovery is forward only** (redeploy the qualified trees; keep the additive schema). The
previous Vercel deployment is still compatible for a frontend rollback by promotion.

Verified: start commands in each deployment manifest; the frontend deployment's health through `vercel curl` before
promotion; `/api/health` database ready and empty-input login 400 on veevee.ai, www.veevee.ai and aistudio-v1.vercel.app;
the three worker entrypoints running; maintenance `enabled:false, available:true` and OPTIONS reaching Django on all
three origins; the signed-out login page with no banner. Signed-in browsing, cancellation, Filters and the rename action
were not exercised in production by the release worker.

### BytePlus key pair and OmniHuman

The pasted BytePlus IAM pair was replaced. The new pair answered a read-only `ListAssetGroups` (200) before the swap and
is now in all three Railway holders (`GOAL4_PREVIEW_PORTRAIT_CONFIGURATION` on api, generation and scheduler) and the two
legacy Vercel Production variables, and in the owner's private env file. **The old pair still works and must be deleted
in the BytePlus IAM console by its owner.** OmniHuman stays OFF: `VEEVEE_OMNIHUMAN` is unset on api and generation and no
per-second price was set. (Superseded: production now has `VEEVEE_OMNIHUMAN=1`; see the pricing reconciliation entry
above.)

### Memory (MiB, current / peak / limit)

| Service | Before | After |
|---|---|---|
| api | 1516.9 / 1606.1 / 3814.7 | 170.2 / 170.2 / 3814.7 |
| generation | 276.5 / 861.1 / 1907.3 | 72.8 / 75.3 / 1907.3 |
| export | 70.1 / 70.9 / 476.8 | 71.5 / 72.5 / 476.8 |
| scheduler | 124.6 / 476.8 / 476.8 | 78.9 / 81.2 / 476.8 |

The scheduler had reached its 500 MB limit six times since 2026-10-23 (`memory.events` max 6, no OOM kill). Watch it.

### Follow-up

Owner: delete the old BytePlus pair; decide OmniHuman (flag on api and generation plus an admin per-second price); delete
the stray Vercel project `vercel` that an unlinked staging directory created during this release (two unpromoted
deployments, no variables); sign-in checks of the new features. Earlier items from 2026-10-23 (old Google AI, ARK,
Magnific and Kling key revocations, storage key rotation, depth-worker token) remain open unless closed elsewhere.

## Production release 2026-10-23 - 5968d4c

Owner-approved release of `5968d4c4dc742101ddf0e8f3077d9304d6400027`, following the exact-commit release gate and 107-check rehearsal on 2026-10-22. This includes permanent generation names and admin-only library changes, the composer changes, model-picker filtering, generation worker rolling dispatch with four slots, the maintenance switch, refactors and Cinema Studio style references.

Maintenance was enabled before the fresh backup, schema changes and credential rotation. The bootstrap frontend was `dpl_Hc1jLeGSZpiEjRQYjD2XxTa4RSm9`. The owner verified signed-in Admin browsing, asset/video details, the maintenance banner and disabled submission before the cutover.

### Migration and backup evidence

A fresh full PostgreSQL 18.6 backup, with globals excluding passwords, was restored into a disposable local database. The bundle SHA-256 was `d625045358cf3763952662f2b02c88ec67ffd3c74fbf65507cbc063df2aaf509`. Backup and detailed evidence remain private outside Git. Restore verification preserved data, ownership, grants, RLS, functions, constraints and triggers.

The exact release image passed the fresh-copy migration and `audit_generation_names`. Production then applied `generation.0003_generation_permanent_name` and `generation.0004_generation_unique_permanent_name`, moving the migration count from 62 to 64, with no pending migrations. All 7,926 generations received permanent names; the unique index is present. The audit reported 1,150 legacy duplicate-name groups across 3,899 rows (largest group 21), accounting for 2,749 rows needing distinct permanent suffixes; 1,082 new ZIP leaf changes are intended, with zero disagreements for frozen exports. Before/after audit counts matched. Queues and active encrypted uploads were empty at the credential cutover.

### Credential changes and remaining work

Rotated the owner, API and shared worker database role passwords in one transaction; replaced `DJANGO_SECRET_KEY` and `AUTH_SECRET` (users must sign in again), the matched API/frontend ingress secret, and `DEPTH_WORKER_TOKEN`. Installed the supplied replacement `GOOGLE_API_KEY`, `ARK_API_KEY`, BytePlus access-key pair and `MAGNIFIC_API_KEY` in their Railway and applicable Vercel holders. Variable target and branch scopes were preserved. No credential values were written into release artifacts or Git.

`KLING_API` was removed from generation and the legacy Vercel holder; `VEEVEE_KLING=0` remains in force. The old Kling key still needs owner revocation in its console. Owner issuer revocations of the old Google AI, ARK, BytePlus and Magnific keys also remain pending. No billed provider creation or live generation canary was run in this window, so replacement-key provider acceptance is not claimed. The offline external depth worker must receive the rotated token before restart.

Every packed storage `.adc` field and `GCP_SERVICE_ACCOUNT_EMAIL` was preserved. Storage key rotation remains deferred to `veevee-gcs-key-rotation` because organisation policy prevents key creation. This release does not close unrelated historical credential cleanup.

### Deployment and essential verification

All four Railway services deployed the qualified source successfully, then restarted on the same release with the rotated credentials. The owner approved parallel deployment for this window.

| Service | Initial qualified deploy | Current deploy after rotation |
|---|---|---|
| api | `8b4935c6-4a94-4ae8-8958-bdf20d8fbabd` | `972195b7-b696-40c6-8ef6-bdabbde5ea64` |
| generation | `e5e7d765-a995-48f8-bee1-02199fd0ec0a` | `c07cc138-50fb-4ca7-b7cd-fc03f6c67e52` |
| export | `970cf0e4-60b8-41d8-8ae8-285ec85ba463` | `f1e4bebd-dd0a-4a50-8f25-1031e72eb9e2` |
| scheduler | `5a3950c7-edb1-437d-82f5-5c6f7e4b4984` | `22aa70ae-53fc-4150-991e-f58f77ddb6a1` |

Final frontend `dpl_BjJwNbEmyWZUB91qSnKtf5g9uqTs` is READY in the intended Production project and promoted. Maintenance is OFF: all three Production aliases return `enabled:false, available:true` with `no-store`, public health reports database ready, and harmless OPTIONS requests reach Django. The exact final deployment passed matched-ingress health before promotion; all three worker entrypoints were running after rotation. Production-origin login requests reach empty-input validation (400), confirming the ingress and origin configuration. A transient 403 during alias propagation cleared before maintenance was disabled. The signed-out browser displays the login form without the maintenance banner. Signed-in verification after the signing-key rotation remains owner-pending; the earlier signed-in maintenance evidence predates that rotation.

Removed obsolete branch-scoped Preview `AUTH_SECRET` and `ARK_API_KEY` variables after confirming their branches no longer exist, under the owner's explicit cleanup approval.

### Memory snapshot and observation

Cgroup memory in MiB (current / peak / limit), before the window versus immediately after rotation and reopening:

| Service | Before | After |
|---|---|---|
| api | 1918.2 / 2120.1 / 3814.7 | 142.7 / 142.8 / 3814.7 |
| generation | 343.6 / 1066.1 / 1907.3 | 64.4 / 65.2 / 1907.3 |
| export | 67.4 / 283.0 / 476.8 | 65.3 / 66.1 / 476.8 |
| scheduler | 112.1 / 419.9 / 476.8 | 72.7 / 73.2 / 476.8 |

These are quiet startup snapshots, not a sustained generation-load result. The required next-day generation-memory watch and issuer revocations remain follow-up work. No background monitor was left running by this release worker.

### Recovery

Pre-window Railway targets were API `e4de5376-81aa-4be9-96d2-50239363a038`, generation `dc65f58a-e3dc-4b2d-a55e-b5534d2c976f`, export `3516a6ec-87b9-43f9-b509-41154d0daa7a` and scheduler `df1fc5d1-ce7e-4f3f-82ff-8b235cb7de6d`; frontend `dpl_4cxqGjvoNGLyaThDMEeCTC8KUCcH`. Those backend images only accept schema count 62. Before rotation, an approved emergency path could restore the freeze-time backup before old-service recovery; exact commands and restore-completeness evidence were recorded privately. It was not needed or executed. The historical API redeploy command was rejected by Railway before any upload.

After credential rotation, recover forward using schema64, the qualified release and current credentials. Do not restore old credentials or promote an old-ingress frontend. A day of generation-memory observation remains required.

## Draft names and media cards (deployed 2026-10-28)

Seedance 2.5 finals share their draft's immutable name reservation while retaining distinct generation IDs.
Migration `generation.0005_generation_name_owner` preserves existing names, historical duplicate ordinals,
counters and frozen ZIP manifests; `library.0006_generation_naming_fallback` adds nullable provenance columns
recording when a finalized Unsorted draft could not keep its shown provisional name (66 migration rows). It requires a controlled maintenance window with generation/folder
writers and workers quiesced through migration and compatible-code promotion. Schema reversal preserves
all names; normal release rollback should retain the additive schema. The admin-only, audited "Rename to
match folder" action adds `generation.0007_explicit_folder_name_rename` (68 migration rows, after the cancellation `generation.0006`); names still stay
put by default. See `docs/architecture/permanent-generation-names.md` for the ownership, rename and rollback contracts.

Chat follows the open folder. Library sequence labels and full chat names overlay the media without a
separate bar; selection controls smoothly displace the library label. Reference hover arrows are removed;
drag, Alt + arrow keys, position controls and their tooltip remain available. New receipts include filenames.
New ZIP media leaves already use full permanent names; actual browser downloads from All generations, a parent
folder, its nested folder and a cross-folder selection all produced `Parent_Child_NNNN` leaves matching the
card and individual download, so no view-dependent shortening exists. A draft and its finals in one ZIP
directory keep that directory: the earliest final keeps the shared leaf, later finals take `_2`, `_3` and the
draft `_draft`; only unrelated historical duplicates use generation-ID subdirectories. Regression coverage also
includes native MOV archive bytes. Frozen older manifests are never rewritten, and a generation
filed before its folder was nested keeps its original permanent name.

Local verification after the latest fixes: 639 frontend tests pass and lint is clean; the focused backend
naming, migration, export and enqueue suites (108 tests) and the four generation-name browser cases pass. The
full backend count and a broad browser run must be recorded from the final qualified run (the earlier broad
browser run passed 135 cases before these fixes).
Upgrade/reversal and existing runtime-role grants pass on disposable PostgreSQL with real-shaped fixtures.
No production access, deployment, restored-production service rehearsal or live-provider acceptance was performed.

## Generation worker queue fix (deployed 2026-10-23)

The generation entrypoint now defaults to four execution slots through
`VEEVEE_GENERATION_WORKER_SLOTS` (optional integer override, 1-8). Its persistent pool
refills each freed slot without waiting for an entire batch, giving running video and upscale
polls, and queued ones already confirmed admissible, the slot ahead of image jobs (oldest first
within each group); videos held by a provider lane or user cap keep their place in line. Admission limits, provider
lanes and the 120-second deployment drain remain unchanged. Admissible queued image
and video cards show "Waiting for a free worker slot" while all execution slots are busy.
Deployed in the owner-approved 2026-10-23 release recorded above.

## Phase summary
| Phase | State | Notes |
|---|---|---|
| P0 Baselines / rollback | PASS (rollback execution NOT VERIFIED) | see below |
| P1 Git baseline | PASS | migrations restored from image; backend byte-identical; suites green |
| P2 Correctness fixes | P2.1, P2.2, P2.4, P2.5 PASS; P2.3 PARTIAL | idempotent enqueue + submit-time portrait check added |
| P3 Versioned image + cutover | P3.1–P3.2 PASS; P3.3 PASS (local, worker hand-off NOT VERIFIED); cutover PENDING (owner OK'd, needs manual-mode session) | see P3 |
| P4 Media off Vercel | Code PASS (local); release with A1/A3 | resolver + direct URLs; frame extraction still via /api/media (no CORS needed yet) |
| P5 UI perf + copy | Code PASS (local); release = A3 | notices, dialogs, error copy, portrait labels, confirmations |
| P6 Retire Blue | PENDING (gate A5) | |
| Credentials | BLOCKED (gate A4) | Higgsfield token exposed |

## P0 - Baselines and rollback (2026-10-13)
| Gate | State | Evidence |
|---|---|---|
| P0.1 Live baseline captured | PASS | Launcher bytes for api/generation/export/scheduler with SHA-256 (api inner `963f2e3b…`, generation `7c533dc5…`, export `5434d153…`, scheduler `c69fd589…`); deployment IDs api `488d4b18`, generation `1bdedd40`, export `1979e20d`, scheduler `0cd7ab06`; image digests (api `sha256:08fc8065…`, generation `sha256:87388045…`, export `sha256:15eadb0f…`, scheduler `sha256:fa5d4e90…`); start commands; limits; env names + value hashes; Vercel production `dpl_5wVSa2cH…` (`782d0bd`). |
| P0.1 Dependency trace | PASS | Green variables reference no Blue host and not `image-video-project.vercel.app`. **Finding F-01:** generation/scheduler `app_origin` and API `GOAL4_PREVIEW_APP_ORIGIN` point to an old `aistudio-v1-*.vercel.app` preview deployment, not `https://veevee.ai` (fix in P3). **Finding F-02:** API launcher env sets `LOCAL_DATA_MODE=fixtures`, `MOCK_GENERATION=1`, `MOCK_ASSET_PROVIDER=1` for the API process (worker runs real providers) - make explicit in P3 settings. |
| P0.2 Green backup | PASS | `pg_dump` 18.6 custom format, 12,972,198 B, sha256 `c7985b5d…`, transfer hash match; globals without passwords. |
| P0.2 Restore + compare | PASS | Restored into isolated local PG 18.4 (socket only). Identical to production: `django_migrations` 60 rows incl. UTC applied timestamps (md5 `e58cd488…`), columns 266, indexes 94, constraints 246, functions 25. Minor-version gap 18.4 vs 18.6 noted. |
| P0.2 Media baseline | PASS | 3 Seedance 2.5 originals `video/quicktime` `.mov` (20.6/13.2/14.9 MB), 2 Seedream PNGs, 1 reference upload - SHA-256 recorded privately. |
| P0.3 Blue backup + restore | PASS | Blue production `pg_dump` 18.6, 11,152,527 B, sha256 `8946cf0c…`, restored: 31 tables, 6,650 generations, 18 users. Last Blue write 2026-10-12 11:14 UTC. |
| P0.4 Rollback set | NOT VERIFIED (documented, not executed) | Per service: deployment ID + image digest + start command + exact variable values (private, hash-pinned). Mechanism: restore variables from private snapshot with `railway variable set --skip-deploys`, then `deploymentRollback`/redeploy of the recorded deployment. Executing it would change production. |
| P0.5 Metrics baseline | PASS | Railway 24 h: API mem peak 1.17 GB / avg 0.44, CPU avg 0.015; HTTP 200 38,736 · 307 27,537 · 404 155 · 401 80 · **502 29** (pre memory raise); generation mem peak 0.98 GB; export 0.07; scheduler 0.15; postgres 0.35. Estimated usage: **Blue ≈5.5× Green memory and ≈6× disk**. Vercel 7 d: effective ≈$0.05–0.10/day (function invocations + origin transfer), billed ≈$0. |
| P0.6 Credential quarantine | PASS (rotation BLOCKED) | Access-key CSV moved from `docs/` to private quarantine. Public-history scan (360 pushed commits): `.higgsfield-mcp-token.json` committed in 3 commits (`e698cbd`, `aa504cc`, `5dfec61`) and also included in the 2026-10-13 review zip → **rotate (gate A4)**. One DSN in `.env.local.example` history is a placeholder. No Google/AWS/OpenAI/private-key patterns found in pushed history. |

### Rollback thresholds (apply to every live step)
Abort and roll back if any of: API 5xx > 1% over 10 min or any 502 burst > 5/5 min; any OOM kill;
memory > 85% of limit for 10 min; generation lease/queue item older than 30 min without progress;
login failures > 3× baseline; media 403/404 > 2× baseline; any duplicate provider submission.

## P1 - Git baseline
| Gate | State | Evidence |
|---|---|---|
| P1.1 Applied migration graph in Git | PASS | **Finding F-03:** production's applied app migrations are the 26 `*_railway_v2_*` / `0001_uploadsession` / `0002_generation_submission_input` / `0004_uploader_provenance` files that existed **only inside the deployed image** - neither HEAD's 49 files nor the WIP tree's 26 recreated `*_baseline_*` files. 16 further `django_migrations` rows are legacy history with no files (ignored by Django, preserved untouched). Branch rebased onto the WIP snapshot (which matches the image's application code) and the image's migration files restored verbatim. Backend now byte-identical to the deployed image for all 291 image files. Against the restored Green clone: `migrate --plan` → "No planned migration operations"; `makemigrations --check --dry-run` → "No changes detected"; 26 applied / 0 unapplied. |
| P1.2 Bring forward intended edits | PASS | Branch is rebased on the WIP snapshot, whose application code is byte-identical to the deployed image (291/291 files after migration restore). |
| P1.3 Deployed frontend imported | PASS | `1950972`: exact Vercel `782d0bd` source (179 files, all byte-identical). Test-contract fixes `c12c31f`: middleware tests set the server-only ingress value and assert caller headers are replaced + fail-closed; unresolvable `asset://` → no display URL; API inventory fixture added. `npm test` 440/440, `eslint src --max-warnings=0` clean, `next build` OK. |
| Backend suite | PASS | Local venv + isolated PG 18.4: 586/590 (4 need libvips/pyvips, absent locally). Production-equivalent image built from `backend/Dockerfile` (Python 3.12, ffmpeg, libvips) + disposable `postgres:18.6`: 588/590; the 2 errors need repo `scripts/` and Node, absent from the image, and pass locally. Every test passes in at least one faithful environment. |
| P1.4 Overlay inventory | PASS (inventory) / contract tests PENDING | 21 embedded code blobs decoded privately and mapped (API: gateway, export admission, portrait pull/presence, private redirect, remote delete, upload registration, tombstones, ready thumbnails, stale-portrait guard, Seedance error copy, gallery registration guard, paid guard; workers: storage adapters, Seedream transport, worker portrait lookup, naming/lease namespacing, read-only pricing, export admission). |
| P1.5 Node remnants | PASS (already removed on WIP base) | Live frontend imports none; routing tests confirm no Node fallback. |

**Finding F-04 (production bug, depth maps):** the Green ingress gateway rejects every depth-worker
route (`POST /api/worker/depth/{claim,heartbeat,progress,upload-url,complete}`) and artist depth
enqueue/status (`/api/generate/depth`, `/api/generate/depth/status`) with
`PREVIEW_OPERATION_DISABLED`/`PREVIEW_PAID_PROVIDER_DISABLED` (403), and the API process has no
`DEPTH_WORKER_TOKEN`. Depth has been unusable since the Green cutover. Hotfix prepared privately
(gateway allowlist + token pass-through, launcher inner sha `287ca2fc…`); allowlist unit-checked.
Depth enqueue writes rows directly (`apps/workers/views.py`) and never reaches paid providers.
Deployment needs owner approval (gate **A0-depth**).

## P2 - Correctness fixes
| Gate | State | Evidence |
|---|---|---|
| P2.1 Non-skipping updates | PASS | `d768416`. `backend/apps/generation/updates.py`: oldest-first `(updated_at,id)` cursor, `next`/`more`, 30 s commit lag, active rows always included; `src/lib/live-cursor.js` drains pages, backs off on errors, ignores rows stuck >30 min for cadence. Tests: 250 changes in one interval, 150 identical timestamps, late commit, active rows (DB-backed); frontend unit tests. |
| P2.2 Media/finalize permissions | PASS | `189826a`. READY uploads readable/referencable by any signed-in user (live parity); unready/cancelled/export hidden; upload mutations, portrait registration and ZIP exports owner-only (live parity - those call sites imported the original function). Finalize-for-all. Allow/deny suite `apps/media/test_shared_access_policy.py`. |
| P2.3 Paid-job safety | PARTIAL | Audit (read-only): **fixed** Gemini re-submits after billed 200/ambiguous 5xx (`ab720df`, `providers/gemini.py`); **fixed** duplicate in-flight finals - finalize serializes on the draft row and reuses a queued/running final, re-finalizing after completion stays allowed per owner (`ab720df`, `enqueue_views.py`); **fixed** ambiguous failures now carry an `uncertainSubmission` marker + artist-facing warning (`82ff6be`). **Fixed (`a1da3c2`):** optional `Idempotency-Key` on enqueue - a re-sent POST returns the first generation (receipt under advisory lock in the insert transaction; concurrent test: 4 POSTs → 1 row). **Partly fixed:** an orphaned video task id after lease loss is now attached to its row when the provider callback arrives (the callback URL carries `generation=<id>`; `coordinator.adopt_orphaned_task` adopts only a row with no task id that was `SUBMISSION_PENDING` or `SUBMISSION_UNCERTAIN` and not held by a live lease; it needs `SEEDANCE_CALLBACK_URL` configured and attaches the first task only, not later best-of candidates). **Open:** Higgsfield preset re-call; duplicate callbacks may re-run best-of judge calls. **Overlay-only protections that must be ported before any overlay removal (P3):** one-shot RESERVED→ATTEMPTING and ATTEMPTING→SUBMITTING DB transitions per POST (stops retry loops and extra best-of POSTs), DB-enforced no-resubmit, endpoint allowlist per active execution, payload limits (candidateCount 1, Seedance MOV, duration ≤15), new-jobs-only reservation, worker RLS. |
| P2.4 Bounded thumbnails | PASS | `189826a`, `apps/media/derivatives.py` (ported live overlay: 32 MB/20 MP caps, one decoder per process, create-only, fallback to original) + `private, no-store` redirects. The caps, tiers and decoder since moved on; `apps/media/derivatives.py` owns the current rule. |
| P2.5 Canvas durability | PASS | `aaa33ad`. Pending draft per board until server ack; keepalive only < 60 KiB; recovery on reopen. Tests for failed save→unmount→reopen and keepalive sizing. |
| Live risk noted | - | Production now allows finalize-for-all (owner request) **without** the in-flight dedupe; until the P3 release, a double finalize from two tabs could submit two paid finals. The confirmation dialog mitigates single-tab double clicks. |

## P3 - Versioned image
| Gate | State | Evidence |
|---|---|---|
| P3.1 Overlays ported | PASS | Folded into source: shared READY reads, finalize, bounded thumbnails, no-store redirects (`189826a`); prefixed GCS namespace (`50be4c5`); Seedance policy copy, Seedream 240 s transport + diagnostics, Gallery registration guard (`0dd731c`); worker portrait/asset projections, stale-portrait GetAsset pre-queue guard (`e24ccd9`). Reviewed runtime app `apps/production_runtime`: paid guard (`b9aef60`), export admission (`5a806b5`), lease/naming namespaces + read-only pricing (`bcb5c1e`), portrait lifecycle - list-only sync, tombstones, create-once registration, remote-first delete (`b2e0c29`). All Railway/DB identity and source-hash pins removed; infra identifiers come from settings. |
| P3.2 Image + entrypoint | PASS (local) | `2fb7d4b`: `deploy/entrypoint.py` + ported ingress gateway (now with depth routes); `backend/Dockerfile` CMD → entrypoint. Matches production process model (gunicorn 1×8, timeout 25, graceful 5). Local smoke on PostgreSQL 18.6: readiness 200, no ingress header 403, health 200, blocked route 403, depth status reaches Django, all three workers start; fresh `migrate` applies the 26 migrations. Logs now go to stdout (production currently writes them to a private file). |
| P3.3 Staging | PARTIAL | Green backup restored into disposable PostgreSQL 18.6 with production roles, RLS and ledger functions. Verified ledger contract as the real roles: worker cannot see unregistered rows or call `reserve`; API `reserve` registers once, replay rejected; worker sees registered row; RESERVED→ATTEMPTING→SUBMITTING once, second claim refused. **NOT VERIFIED:** a full staged enqueue→worker run through the new image - blocked by the session permission classifier as a potential paid transaction even though no provider keys exist; needs owner permission to run. Portrait registration/delete behaviour tests with a fake BytePlus client are still missing (logic unchanged from production). |
| P3.4 Cutover | **API, export worker, scheduler** on the versioned image (generation worker rolled back to the old launcher after the 18:34 regression, see incident) (API 11:51 UTC; export 12:06; scheduler 12:11; generation worker 12:59 at an idle moment). API later redeployed with `DEPTH_WORKER_TOKEN` (F-04 fixed) and `549df6e` (rejected-portrait delete) | Three harmless failed attempts first (start command ignored from railway.json; health check on $PORT). Added service variable `PORT=18081`, start command set on the instance. Public health/me/history verified through veevee.ai; live logs: 200/401/307 only, no errors. Rollback: redeploy `488d4b18` + restore launcher start command. |

Known deliberate differences to verify at cutover: `config/wsgi.py` adds the repo's slow-request
and terminated-body wrappers (production called `get_wsgi_application()` directly); API logs go
to stdout; API gets `PUBLIC_APP_URL=https://veevee.ai` (F-01) and `DEPTH_WORKER_TOKEN` (F-04).
**F-05 (to investigate):** depth rows are created without `reserve()`, so under the worker-role
RLS the scheduler may not see them for depth reconciliation.
**F-06:** the gateway forces `Cache-Control: no-store` on every response (kept for parity), with one
exception: a `GET`/`HEAD` 200 under `/api/media/` whose upstream header is exactly
`private, max-age=31536000, immutable` keeps that header, so immutable WebP derivative bytes are
cached by the browser. Masters, redirects and every other route still get `no-store`.

## Incident 2026-10-13 10:27–10:33 UTC - failed Seedance jobs
Investigated read-only. Jobs `f0d8c76f`, `423ac2b7` (and `e0f57d0b` with the same references) carried
reference 12, Gallery portrait "R01_SC008_0008 (1)", soft-deleted (PreviewDeleted) at 07:42 UTC. The
worker guard refused it before any provider call (no charge; admin spend counts only succeeded rows).
Gaps: no submit-time check for plain portrait URLs, message did not name the portrait, composer could
not show it. **Fixed (`f925a7e`):** enqueue refuses removed/unready portraits with 400
`PORTRAIT_UNAVAILABLE` + reference index; worker message names the portrait; composer marks the card
"Unavailable" and blocks resubmit until removed. Verified in the local image rehearsal.

## Data reconciliation Blue → Green (2026-10-13, owner request)
Compared the Blue production dump (Blue unchanged since 2026-10-12 11:14 UTC) with Green.
- **Restored:** 21 generations created on Blue between 2026-10-10 18:46 and 2026-10-12 16:43 IST
  (20 images, 1 Seedance MOV) that never reached Green. Their media were already in the Green
  bucket under canonical keys (70/70 objects, 360 MB; Green reads canonical first). Imported in
  one transaction after a full pre-restore backup (private `backups/`), refusing on any existing
  id or missing user/project/folder. Naming clashes (20 of 21 Blue serials were already used in
  Green) resolved by appending after Green's highest serial per namespace; counters bumped; Green's
  existing names unchanged. Verified: 21 present + named, counters = max+1, rerun refused.
- **Not restored (owner decision / deliberate deletions):** 12 portraits + 12 portrait groups (owner:
  do not restore; Green copies of the same BytePlus assets were bulk-deleted by a user on
  2026-10-12 19:17 IST); 12 material assets (present in Green, edited, then deleted by their creator
  on 2026-10-12 18:59 IST and partly re-created).
- **Left as is:** shared rows where Green is newer (portrait statuses, folder colours, one canvas);
  one folder move made on Blue (folder `cd6a30f1`) not applied; 189 Blue-only activity-log rows.

## Incident 2026-10-13 18:34–18:55 IST - new generation worker failed Seedance jobs
`video_execution.read_assets` used `provider_asset_projection` without importing it (ported in
`e24ccd9`); every native Seedance job inside a project with material assets failed with NameError
before provider submission (10 jobs; ledger ATTEMPTING; nothing charged). Generation worker rolled
back to deployment `12917ca5` (old launcher + old image) at 18:55; fix `9317b27` + tests; release
gates built so the class of bug is caught locally (both gates verified to fail on it). **Generation
worker remains on the old launcher; redeploy only with both gates passed and owner approval.**
Owner: no production or Railway deploys for the rest of 2026-10-13.

## Portraits - BytePlus quota (2026-10-13)
Registrations fail since 18:21 IST with `QuotaSharedPoolExceeded`. Remote assets still held: 59 Active
+ 51 locally archived (PreviewDeleted without remote delete). Freeing the 51 needs remote DeleteAsset
calls - irreversible on BytePlus - **owner decision pending**. Fixed: definitively rejected
registrations can now be deleted (`549df6e`).

## Automatic portraits + full local stack (2026-10-14, local only)
Owner: no deploys on 2026-10-14; make Veevee fully functional locally first. Done locally: the
managed BytePlus portrait pool (see `managed-portraits.md` for rollout/rollback), the full local
stack (`local/README.md`: every service, fake providers, frontend, real depth worker on the Mac
GPU) and an end-to-end smoke that passes for images, Seedance draft→final MOV, ZIP export,
automatic portraits and depth. Findings fixed on the way: portrait settings blocked by the gateway;
launcher did not pass the portrait flag or give the generation worker/scheduler BytePlus asset
credentials; depth worker could not upload on local storage. Observed, unchanged (pre-existing,
also in production rows): a Seedance submission refused with 400 keeps its estimated
`cost_cents` on the failed row.

## Portraits v2 - Portrait Gallery, first come first served, missed-face recovery (2026-10-16, local only)
Branch `feat/portraits-v2`, not deployed, flag still off everywhere. Backend: migration
`assets.0006_portrait_gallery` (additive; `MIGRATION_ROWS` = 60, 61, 62), one hidden pool group adopted by
name, strict first-come-first-served slots, janitor recovery (stuck DELETING/PROCESSING, queued uploads,
hidden assets), shared Gallery API (`/api/portraits`), old portrait routes 410 in managed mode, Seedance
face rejections teach the face scan so Retry sends `asset://`, `portraits_cutover` command for the old
BytePlus assets. Rollout order, owner approvals and rollback: `managed-portraits.md`. Not done pending
owner confirmation: raising `admission.MAX_CONCURRENT['video']` to 8.

## Release 2026-10-15 - Magnific image + video upscale (owner approved)
Root cause of "upscale not working": since the Green cutover the gateway refused
`POST /api/generate/upscale` (F-07), and behind it the paid guard, the old-launcher worker, the
missing `MAGNIFIC_API_KEY` and the media-host allowlist also blocked it. Fixed on
`hotfix/magnific-upscale` (cut from the API's deployed `549df6e`, merged here), together with
the four Magnific video upscalers (Creative, Turbo, Precision, Topaz) and every documented parameter.

| Service | Deployment | Commit | Previous (rollback target) |
|---|---|---|---|
| API | `bb17da6d` | `a3b5d12` | `9b746f72` (`549df6e`) |
| scheduler | `86fc3d69` | `b611237` | `c1cc996f` (`086e8aa`) |
| generation | `c3ad599f` (versioned image, A1 for this worker) | `a3b5d12` | `12917ca5` (old launcher: restore its start command and `Dockerfile.worker` first; that file left the tree, recover it with `git show 1fed00c:Dockerfile.worker`) |
| Vercel | `dpl_qgFuZGXbXE8LKPAqJYjX8Ktj7PNC` | live files + upscaler UI (200 files, sha1-matched) | `dpl_9vNHNfyd2XiMKcefETJudHfbtetY` |

- Flag `VEEVEE_MAGNIFIC_UPSCALE=1` on API + generation; `MAGNIFIC_API_KEY` on generation only (the
  only reader). Feature rollback: set the flag to 0 and redeploy the API.
- Live checks: image Precision V2 + Creative and video Creative 720p succeeded on veevee.ai.
- Found live and fixed (`4c5f0b0`): image results come from `ai-statics.magnific.com`, video results
  from `cdn-magnific.freepik.com`; only the latter was allowlisted, so the first image job polled
  until the worker was redeployed, then completed.
- Hardened (`a3b5d12`) for large media on the 2 GB generation worker (the deployed entrypoint selected one slot): image results stop at
  80 MB while streaming and are validated by a sequential libvips decode (was: read up to 512 MB,
  then a full Pillow decode of up to 160 MP); an oversized, unreadable or undownloadable result fails
  after three attempts instead of polling forever; video masters stream to disk with a 4 GB cap and
  a 600 s budget.
- Both gates passed for every deployed commit; gate 1 also passes on this merge.

## F-07 - gateway blocks features in production (kept for parity)
The live ingress gateway refuses `POST /api/generate/upscale`, `/api/audio/transcribe`, admin writes
(`/api/admin/*` POST/PATCH/DELETE: user create/edit/delete, limits, pricing), agent message POSTs and
`/api/queue/execute`. Unchanged by the cutover; enabling them is a separate owner decision.
Upscale is open since 2026-10-15 behind `VEEVEE_MAGNIFIC_UPSCALE` (see the release above).

**Fixed in code 2026-10-19 (branch `fix/unblock-production-features`), not deployed.** Each route had
more than one layer blocking it:
- Audio transcription: gateway; the paid guard refused the worker's Gemini POST (audio bypasses
  `execute_admitted`); the view created its row without `reserve()`, so worker RLS hid it (requests
  ended in a 504 "still pending"). Now: the API registers the intent in the transaction that creates
  it, the worker claims RESERVED→ATTEMPTING only after its own never-replay claim committed, and the
  single POST must be the configured model's `generateContent` with this job's exact snapshot bytes,
  MIME and prompt (ATTEMPTING→SUBMITTING). A refused claim provably sent nothing and ends the row.
- Admin agent chat (admin-only, no job row): gateway; paid guard. Now: a dedicated
  `AgentTransport` (exempt like the BytePlus asset transports) that allows only POST
  `generateContent` on `AGENT_LLM_MODEL` (default `gemini-flash-latest`) with the agent's own system
  prompts and tool sets, no generation config, bounded body.
- Admin users/pricing/limits/user-limits, workspace and the read-only dependency status, plus the
  workspace, template-usage, content-log and ai-log reads: gateway only (`ADMIN_READ_PATHS`,
  `ADMIN_MUTATIONS`). Django answers 401 without a session and 403 for a non-admin.
- Closed since the catalog/gateway hardening (`769c135d`): the legacy `/api/uploads/presign` (route
  removed) and `/api/uploads/local` upload paths (`LEGACY_UPLOAD_PATHS`); the resumable
  `/api/uploads/init` handshake replaces them. The gateway also decodes the path once and refuses
  double-encoded, NUL, empty and dot segments before any allowlist decision.
- Still closed: runtime audit (writes rolled-back fixtures into the live database and runs the
  executor; MIG-04 assumes Cloud SQL), Higgsfield token seeding (no Higgsfield model is offered; it
  stores a provider credential), the retired schema endpoint, webhooks, queue execute, worker export
  access. The dashboard shows the first two as off instead of failing.
- No production variable changes are needed.

## P5 - UI performance (progress)
- `5cae45a`: one mounted assets panel (desktop only when open; drawer on mobile); ZIP status poll backs off, pauses when hidden, stops after 2 h; depth status 12 s only in Depth mode, else 60 s.
- `de7c76c`: draft videos marked with a dashed amber border + "Draft" label (owner request).
- `766cafd` watchdog/lazy chat video; `73fbd99`/`0bab3e9` cross-scope cache + page-1 merge; `4122c1e` bounded uploads.
- `9bb5d23` alert() → in-app notices; `2228407` prompt()/confirm() → in-app dialogs; `e02aee1` concise copy,
  neutral portrait labels, quieter reference strip; central API error copy (codes never shown raw).
- Frontend suite 469/469, lint clean, `next build` OK.
- Frontend suite 452/452, lint clean, build OK.

## Backend audit batch notes (branch `fm/veevee-audit-be-rest`)

- **VIDEO_BEST_OF** (generation worker env). Unset or empty: video generation submits one task. When set, and the model
  has the `videoBestOf` capability, the request has reference images and it is not a draft finalization, the worker
  submits 2 to 3 tasks (the value is clamped to 2..3, an unparseable value means 2) and keeps the best. Each extra task is
  billed. The production value is not recorded here: the owner must confirm it.
- **FACE_BEST_OF** (generation worker and API env, read by spend admission). Applies to image requests that ask for the
  face judge: it is the number of candidates generated per request (spend admission multiplies the estimate by it,
  capped at 4, default 2 when unset or invalid; the image executor bounds the count by image size). The production
  value is not recorded here: the owner must confirm it.
- **Login and OAuth rate limits** (branch `fm/veevee-login-ratelimit`; replaces the off-by-default per-address buckets
  from this batch). Why the old ones shipped off: Railway's edge appends the address of the peer that connected to it,
  which on Green is a Vercel egress address, so the last `X-Forwarded-For` entry named no artist and one attacker could
  have exhausted a shared bucket for everyone. They are now keyed on an address only our own hops can vouch for.
  - *Trust chain.* `src/middleware.js` writes Vercel's `x-vercel-forwarded-for` (which a caller cannot overwrite) to
    `x-veevee-client-ip`, replacing any caller value. `deploy/gateway.py` authenticates the ingress secret, drops every
    `x-veevee-client-ip*` header from the request and, when the value is a valid IP, forwards it with
    `X-Veevee-Client-Ip-Proof` (`v1.<unix s>.<HMAC-SHA256>`). Django (`apps/common/client_address.py`) accepts the address
    only with a valid proof under `VEEVEE_CLIENT_ADDRESS_KEY` (at most 120 s old). The key is derived by
    `deploy/entrypoint.py` from the ingress secret, so **no new Railway or Vercel variable is needed** and Django never
    holds the secret. `X-Forwarded-For` and `X-Real-IP` are never used. A private, loopback, link-local, CGNAT or
    documentation address is untrusted; IPv4-mapped IPv6 counts as IPv4 and IPv6 collapses to its /64.
  - *Untrusted fallback.* When the address is untrusted (no header, bad or stale proof, no key, non-public address, or
    `VEEVEE_ADDRESS_RATE_LIMITS=0`) every per-address layer stands down and only the per-account login layer applies, so
    a shared bucket can never block every artist. The MCP service strips the headers and signs nothing.
  - *Login layers* (`login_attempts`, shared by every API instance, no migration): account (any address), account at
    one address, and address across accounts. An attempt is reserved before the password is checked, under a per-key
    PostgreSQL advisory lock, and the reservation stays as the recorded failure unless the password is right. A refused
    attempt writes nothing, so hammering an account never lengthens its own lockout. After a success the address is
    remembered for 30 days; from it every tier of the account-wide layer stands down (including the 1 h and 24 h tiers),
    so a stranger guessing at an artist's account cannot lock that artist out at home (the account-at-address and
    address layers still apply there). From any other address, or with no trusted address, all account tiers apply, so
    20 failures in a day lock the account there for up to 24 h.
  - *OAuth layers* (`mcp_rate_windows`): `POST /api/oauth/register` per address; `POST /api/oauth/token` per address
    (before the client is looked up, so probing unknown client ids is limited) and per client and address. No
    per-client-only or global ceiling exists on purpose: a shared identity would let one caller lock every agent out.
  - *Backoff and lockout response.* Every layer is a list of tiers, so persistent guessing earns a longer wait. Login
    refusals answer 429 with `Retry-After` computed exactly (when the next attempt would be admitted); OAuth refusals
    answer 429 `slow_down` with `Retry-After`.
  - *Settings* (API env; each layer is `limit:seconds,...`, shortest window first; `off` or empty switches that layer
    off; a malformed value logs `ratelimit_config_invalid` and keeps the default; a change needs an API restart):

    | Variable | Default | Notes |
    |---|---|---|
    | `VEEVEE_ADDRESS_RATE_LIMITS` | on | `0` switches every per-address layer off; they also need a trusted address |
    | `LOGIN_MAX_ATTEMPTS` | 5 | First tier of the account layer; `0` switches the whole login throttle off |
    | `VEEVEE_RL_LOGIN_ACCOUNT` | `5:900,10:3600,20:86400` | Replaces `LOGIN_MAX_ATTEMPTS` when set |
    | `VEEVEE_RL_LOGIN_PAIR` | `10:900,20:3600,40:86400` | One account at one address |
    | `VEEVEE_RL_LOGIN_ADDRESS` | `50:900,150:3600,500:86400` | One address across accounts |
    | `VEEVEE_RL_OAUTH_REGISTER` | `5:60,20:3600,60:86400` | Per address |
    | `VEEVEE_RL_OAUTH_TOKEN_ADDRESS` | `120:60,600:3600` | Per address, before the client lookup |
    | `VEEVEE_RL_OAUTH_TOKEN_CLIENT` | `60:60` | Per client and address |

    Failure rows are kept for the longest configured window plus an hour (the scheduler's `cleanup_login_attempts`).
  - *Visibility.* A lockout logs one JSON line `rate_limit_lockout` (logger `veevee.ratelimit`; layer, a hash of the
    subject, limit and window; never an address or e-mail) per subject per window. Hourly counters (kept 8 days, bucket
    `rl:evt:*` in `mcp_rate_windows`) count blocked attempts per layer and requests with and without a trusted address.
    The admin Status tab shows them as "Login Rate Limits": unknown while no request carried a trusted address or the
    address layers are off, otherwise ok, with the first 8 hex characters of the address buckets seen in the last hour.
  - *Rollout order.* API first, then Vercel: with only one side deployed the address is simply untrusted and nothing
    breaks. During a rolling deploy an API instance still on the old code deletes `login_attempts` rows older than 15
    minutes and every `known:` row on its cleanup pass, so for that window the longer tiers and remembered addresses
    can be shortened. That only loosens limits, transiently, and the account layer keeps its 5 per 15 minutes.
  - *Staging verification (confirms each artist's real address arrives).* Use throwaway e-mails only.
    1. Deploy the API, then the Vercel build, to staging. In the API gateway startup log, `gateway_listening` must show
       `"client_address": true`.
    2. From the network you are on, submit 3 wrong passwords for `ratelimit-check@example.invalid` on the login page.
    3. Open the admin Status tab, "Login Rate Limits". Expect status ok, "with a trusted client address" of at least 3
       and an address bucket prefix in the list. `unknown` with 0 trusted means the address is not arriving: the Vercel
       build lacks the middleware change, the gateway and Django disagree on the key, or the request skipped Vercel.
    4. Compute the expected prefix for your public IP (for IPv6 use the /64 form, e.g. `2606:4700:4700::/64`) and check
       it is in the list: `python3 -c "import hashlib,sys;print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:8])" 203.0.113.7`
       (use your real address).
    5. Repeat from a second network (a phone hotspot). A second, different prefix must appear. If both networks show
       the same prefix, the address is a shared hop address: keep `VEEVEE_ADDRESS_RATE_LIMITS=0` and stop.
    6. Optional lockout check: set `VEEVEE_RL_LOGIN_ADDRESS=3:900` on staging, restart, submit 4 wrong logins for four
       different throwaway e-mails; the fourth answers 429 with `Retry-After`, a request from the second network does not.
  - *Roll back.* `VEEVEE_ADDRESS_RATE_LIMITS=0` (every address layer), or `off` on one `VEEVEE_RL_*` variable. The
    per-account login layer stays on unless `LOGIN_MAX_ATTEMPTS=0`.
- **Push cutoff**: migration `canvas.0020_notification_push_cutoff` marks every notification that exists when it runs
  as pushed, so the new push sender (which pushes unpushed notifications up to 7 days old) sends no stale pushes.
- **Upload keys outside `uploads/canvas/`**: the BE-006 rule hides stored SVG only for the canvas namespace. Older
  pre-session upload keys outside `uploads/canvas/` stay readable by design and are not rewritten.

## Owner approval gates
- **A0-depth** Depth hotfix: gateway allowlist for depth routes + `DEPTH_WORKER_TOKEN` (value from the existing depth-worker config, never printed) on the Green API, then API redeploy.
- **A1** Green cutover to versioned image (P3), one service at a time.
- **A2** Bucket CORS + direct-media release (P4).
- **A3** Frontend release(s) (P5).
- **A4** Credential rotation: Higgsfield token (public history + zip), BytePlus ARK key and Google API key (exposed in a session log), deactivate the quarantined access key, verify the DB passwords in `docs/goal4/tools/qualify-green-private-auth-*.py` (untracked, owner's main checkout only).
- **A5** Blue shutdown (`railway down`, no deletion), pause Vercel `image-video-project`, remove unused Vercel secrets.

## Next safe action
2026-10-20 ~08:50 UTC: **released `main` `0eb5a6e`** (#93 Kling Image 3.0 / 2.1 behind `VEEVEE_KLING`; #94 exact
provider errors in artists' messages plus the admin Errors tab at `/api/admin/errors`). Release gate and rehearsal
passed on the commit. Railway api `1d302de7`, generation `41e981ea`, export `3516a6ec`, scheduler `df1fc5d1`; Vercel
`dpl_4cxqGjvoNGLyaThDMEeCTC8KUCcH` (built with `--skip-domain`, verified with `vercel curl`, promoted 08:49:55).
Deploy order was generation, api, export, scheduler, so the api never admitted a Kling job an old worker would refuse.
Variables (names only): `VEEVEE_KLING=1` on api and generation, `KLING_API` on generation only; `KLING_API_HOST` unset.
No migrations. Rollback targets: api `201c65aa`, generation `cf500cfb`, export `65974829`, scheduler `a4e6b1e1`,
Vercel `dpl_7fhSdebmD9TA8VjCoERgPmdb3Bqi` (the `8b3e02a` set; that code ignores the Kling variables).
- **Failed first generation attempt (08:19-08:22 UTC):** deployment `96d3ad42` crashed at startup with
  `ModuleNotFoundError: No module named 'config'` and was rolled back to `cf500cfb` (as `55b5687e`, same image). The
  staging directory sat inside another Git checkout whose `.gitignore` has an unanchored `config/` rule; `railway up`
  applied it and dropped `backend/config/` from the upload. Restaged outside any Git checkout (no ancestor ignore
  files, `backend/config/settings` present) and redeployed. No job was queued; the worker was absent about 2 minutes.
  **Stage `railway up` directories outside every Git checkout.**
- Verified: api readiness, `/api/health` 200 through `www.veevee.ai`, signed-out `/api/admin/errors` 401, no 5xx after
  the api switch; a queued Seedance job finished before the worker switch and the next Seedream job succeeded across
  it; scheduler leases renewing. Both production domains are in the Green browser origins (all HTTPS, no wildcard);
  the owner's signed-in tab sent CSRF-protected `POST /api/generate/image` requests through the new frontend (200).
  The Errors data lists the three 2026-10-19 Seedance `InputAudioSensitiveContentDetected` failures (HTTP 400, blamed
  input and request id kept), whose messages now name the provider code. The old api deployment reads CRASHED only
  because the entrypoint exits 1 after a graceful SIGTERM shutdown.
- Memory (current / peak / limit): before the deploy api 2.33 / 2.46 / 4 GB (1.65 GB the evening before: still
  climbing about 0.7 GB a day), generation 0.73 / 1.01 / 2 GB, export 0.08 / 0.21 / 0.5, scheduler 0.10 / 0.11 / 0.5;
  at 09:05 api 0.24, generation 0.13, export 0.06, scheduler 0.08 GB. Keep watching the api.
- **Kling canaries blocked by the Kling account:** the owner's Kling Image 3.0 and 2.1 jobs (2K, 21:9) each got one
  create POST answered HTTP 429, code 1102 "Account balance not enough" (prepaid resource pack depleted or expired;
  the same answer hit two jobs on 2026-09-05; last Kling successes 2026-08-17 / 08-19). The Bearer key was accepted
  (auth errors are 1000-1004), the ledger ended in `SUBMITTING`, no task was created, no retry, nothing billed (spend
  totals count only succeeded rows). The result host is still unconfirmed. Artists see the busy copy for 1102
  (`failure_copy.py`), which is misleading for an unfunded account.
- **Kling switched off ~09:03 UTC (owner):** `VEEVEE_KLING=0` on api and generation (`KLING_API` kept; it is inert
  while the flag is off), same images redeployed: api `e4de5376`, generation `dc65f58a`. Both Kling models are refused
  at enqueue ("Kling Image 3.0 is not enabled. Choose another image model."). Rollback targets for this step: api
  `1d302de7`, generation `41e981ea`.

**Re-enable Kling:** top up or renew the Kling resource pack; set `VEEVEE_KLING=1` on api and generation and redeploy
(generation first, then api); run one Kling Image 3.0 2K and one Kling Image 2.1 1K job from a signed-in session;
confirm one create POST each, ledger `SUBMITTING`, and a result host of `h1.inkwai.com` or `cdn.klingai.com`. Any other
host needs an allowlist code change and deploy.

2026-10-19: **Kling Image 3.0 / 2.1 merged to `main`, not released (flag off).** Production had no Kling key and
the paid guard refused every Kling job ("Only configured Gemini or Seedream image providers authorized"). Kling is
now admitted only with `VEEVEE_KLING=1` on API and generation, pinned to the one create endpoint on the Kling host
and to the job's own model code, `n=1`, ratio and size; with the flag off the composer's Kling choice is refused at
enqueue as "Kling Image 3.0 is not enabled". `KLING_API` (Railway variable on generation only; the API never holds
it) and an optional `KLING_API_HOST` (a `*.klingai.com` origin, else startup is refused) reach Django only while
the flag is on. Result hosts `h1.inkwai.com` (Kling's API reference example) and `cdn.klingai.com` (published sample
responses) join the generation worker's media allowlist with the flag; neither is seen live yet, and on
2026-10-15 Magnific image and video results came from different hosts, so the first live canary must confirm the
real host (an unlisted host leaves the job running and re-polling until the allowlist is fixed). Also: a Kling
image whose poll or download was interrupted after Kling accepted it now resumes polling without a claim (the
guard used to refuse the resume and leave it running forever), and Kling images no longer count in or wait on
the Gemini spend window. Before setting the flag: one owner-approved live canary per model (about $0.03 each).

2026-10-19 ~09:30 UTC: **released `main` `8b3e02a`** (#91: audio transcription, admin agent chat, admin user/limit/
pricing changes and Status unblocked; runtime audit and Higgsfield token seeding stay closed). Release gate and
rehearsal (89/89) passed on the merge commit. Railway api `201c65aa`, generation `cf500cfb`, export `65974829`,
scheduler `a4e6b1e1`; Vercel `dpl_7fhSdebmD9TA8VjCoERgPmdb3Bqi`. No variable changes (`VEEVEE_GEMINI_OMNI=1` kept).
Queue was empty. Signed-out probes through veevee.ai: transcribe/admin routes reach Django (401), runtime audit and
set-token refused by the gateway (403). Pending: first real transcription and agent message (only fakes so far).
Rollback targets: api `0182d113`, generation `ecaca500`, export `49383387`, scheduler `73b333ed`, Vercel
`dpl_H2HM8MQuUaTh4McsPpFBkoUDza2V`.

2026-10-19 ~05:22 UTC: **released `main` `4e7a915`** (#86 rate-limit hardening + memory fix, #87 Gemini Omni
Flash 1.1, #88 viewer navigation, #89 favourite star). Release gate and local rehearsal passed on the commit.
Railway api `622f8afa`, generation `9c46f08b` (after the flag: `0182d113`, `ecaca500`), export `49383387`, scheduler `73b333ed`; Vercel
`dpl_H2HM8MQuUaTh4McsPpFBkoUDza2V` (built with `--skip-domain`, verified with `vercel curl`, promoted). No
migrations, no variable changes. One queued Seedance job went through the worker switch and succeeded.
~05:50 UTC: owner-approved live probe of `gemini-omni-1.1-flash` (4 s, 360p, from the generation service) completed in ~21 s with an inline MP4 in `steps[].content` (the shape `omni.extract_video` reads); then `VEEVEE_GEMINI_OMNI=1` set on api (`0182d113`) and generation (`ecaca500`), same image. Flag rollback: unset it. Rollback targets: api
`e48952f3`, generation `c1a4f34b`, export `1c4c5afe`, scheduler `a1a04621`, Vercel
`dpl_CJvLGB5Woi3nSpaTeTaM3DdWciSs`. Pending: watch Railway memory on generation and API for a day.

2026-10-18: **context-aware viewer navigation merged to `main`, released 2026-10-19.** The viewer's arrow keys walk the
list it was opened from (the grid's folder/Unsorted/filter scope in grid order, a chat thread, or nothing for a
lone card), continue into the next keyset page of the same scope instead of wrapping early, and Up/Down follow the
card's column again. The thumbnail shows at once and neighbours are resolved in one batched `media-resolve` and
warmed from direct storage URLs (images only; video masters are never prefetched), so stepping adds no per-step
`/api/media` traffic through Vercel. Real GCS signed URLs are verified only after deploy.

2026-10-18: **Gemini Omni Flash 1.1 merged to `main`, released 2026-10-19 (flag still off).** Google shuts `gemini-omni-flash-preview`
down on 2026-10-22 (replacement `gemini-omni-1.1-flash`, GA 2026-08-27). The old model is retired (new jobs
refused with a clear message; history still renders and counts in the Gemini spend window). Omni video never
passed the paid guard in production; 1.1 is admitted only with `VEEVEE_GEMINI_OMNI=1` on API and generation,
pinned to the Interactions create endpoint and the job's own ratio/size/length. 360p/720p, 4-10 s, 11 estimator
cents/s at 720p. Before setting the flag: one owner-approved live probe (4 s 360p, about $0.14).

2026-10-18: **rate-limit hardening merged to `main`, released 2026-10-19.** Audit of every provider and our own API: Gemini 429s no
longer retry inside the job (the paid guard refused the retry and users saw a generic error after ~33 s);
provider overload codes show the busy copy; a Seedance job whose output download fails frees its lane slot and
gives up after 6 h; our own slow-call 429 is retried by the client and slots are half the API threads; portrait
assets are refused only for image-content errors and a stuck image no longer blocks the upload queue; worker and
scheduler loops survive database errors; `MALLOC_ARENA_MAX=2` plus a per-job `malloc_trim` stop the memory
ratchet (generation worker reached 1.84 GB of 2 GB, API 2.5 GB of 4 GB, released only by deploys). Watch Railway
memory after the next deploy. The local fake provider server takes `/control {"faults": [...]}` to replay limits.

2026-10-17 ~09:50 UTC: **hotfix `981f993` released** (API `e48952f3`, generation `c1a4f34b`, scheduler
`a1a04621`, export `1c4c5afe`, Vercel `dpl_CJvLGB5Woi3nSpaTeTaM3DdWciSs`; one video was running and finished
normally). BytePlus answered CreateAsset with 400 `QuotaWriteQPMExceeded` during an 11-portrait burst; it was
taken as a refusal and 4 face images were marked "send inline" (marks removed in production at 09:30). Write
limits now pause registrations for 60 s without judging the image. Admission caps running tasks per BytePlus
Seedance model (Admin -> Limits -> Seedance tasks per model, default 3 for the Individual account; BytePlus
queues anything above its own limit out of sight), 8 videos overall, 8 per user. Rollback targets: API
`29e6134f`, generation `8ba0b263`, scheduler `e001f0e4`, export `f7bdca38`, Vercel `dpl_CZA4uTxE9dcVPyNTBzLJsNCk9RpZ`.

2026-10-17: **released `ee821c0`** (portraits v2, failure copy, image limits, 8 jobs per user / 16 videos
overall, plus the 2026-10-16 merges). Railway API `29e6134f`, generation `8ba0b263`, export `f7bdca38`,
scheduler `e001f0e4`; migrations 60 -> 62 (owner, `assets.0005`, `assets.0006`); `portraits_cutover` removed
28 old BytePlus groups / 46 assets and retired 239 `portrait_assets` rows; `VEEVEE_MANAGED_PORTRAITS=1` on API,
generation and scheduler; `settings.maxConcurrentJobs` = 8; Vercel `dpl_CZA4uTxE9dcVPyNTBzLJsNCk9RpZ`.
Rollback targets: Railway api `5fb7579d` (flag off, same image) or `bb17da6d` (pre-release; needs the
`managed_portraits_rollback` first, migrations are at 62), generation `1c01462b`/`c3ad599f`, export `04df8e9e`,
scheduler `bbc4ebd2`/`86fc3d69`; Vercel `dpl_qgFuZGXbXE8LKPAqJYjX8Ktj7PNC`. Old portraits cannot come back.
Pending: owner face canary (paid Seedance job with a face reference); confirm the BytePlus account allows 16
concurrent Seedance tasks.

**Incident 2026-10-17 08:16-08:19 UTC (about 3 min):** `/api/*` on veevee.ai returned 503
`BACKEND_ROUTING_UNAVAILABLE` after the first frontend deploy. Production deployments had received
`DJANGO_API_ORIGIN` and `GOAL4_PRIVATE_INGRESS_SECRET` per deployment from a private file left on the old Mac;
the project only had them for Preview. Rolled back to `dpl_qgFu...`, then added both as encrypted Production
project variables (values derived from the Green API configuration, identical to Preview), built with
`--skip-domain`, verified the deployment with `vercel curl`, then promoted. Future frontend deploys need no
private file; always deploy with `--skip-domain`, verify, then promote.

2026-10-15: the generation worker now runs the versioned image (`a3b5d12`, release above). Any
later worker deploy from this branch carries the Magnific code; keep `VEEVEE_MAGNIFIC_UPSCALE` set.

2026-10-14: no deploys (owner). Managed portraits are ready for an approved rollout per
`managed-portraits.md` after the generation-worker redeploy and the BytePlus cleanup decision.

No deploys on 2026-10-13 (owner). Next: with owner approval, redeploy the generation worker from a
commit that has both gate passes (latest: `f61caef`), at an idle moment, then watch the first jobs.
Pending owner decisions: BytePlus quota (free 51 archived remote assets vs raise quota), paid canary
budget, A4 credential rotation, A5 Blue shutdown, frontend follow-up (library-full banner,
character-delete copy).

## Inherited open items (August 2026 remediation tracker, not re-verified)
The tracker was retired with the migration docs (see `docs/README.md`). These rows were not
`resolved` there; several describe the Vercel/Node or GCP era and may no longer apply. Triage before
acting on any of them.

| ID | Item | Tracker state | Last verified |
|---|---|---|---|
| SEC-01 | Exposed AWS access key is unrotated | monitoring | 2026-09-04 |
| SEC-05 | Higgsfield refresh has no distributed lock | in_progress | 2026-09-01 |
| SEC-07 | No Content-Security-Policy | open | 2026-08-18 |
| COST-01 | Duplicate S3 history remains billed | monitoring | 2026-09-03 |
| COST-03 | No CDN in front of GCS | open | 2026-08-18 |
| COST-07 | Pricing rows contain unverified placeholders | open | 2026-08-18 |
| REL-01 | Dead depth worker strands a running job | in_progress | 2026-09-04 |
| MIG-04 | Cloud SQL is staged but not live | in_progress | 2026-09-01 |
| MIG-05 | Cloud CDN is not provisioned | open | 2026-08-18 |
| MIG-06 | Rollback credentials were never removed | monitoring | 2026-09-03 |
| VER-04 | Depth worker lacks end-to-end production/GPU verification | open | 2026-08-29 |
| VER-07 | Thumbnail warm-up was never run | open | 2026-09-01 |
| VER-08 | Kling 2K reference rule lacks controlled probe | in_progress | 2026-09-01 |
| VER-09 | Seedance continuation relies on third-party evidence | open | 2026-08-18 |
| VER-10 | Kling seed support is unconfirmed | in_progress | 2026-09-01 |
| VER-12 | Audio surcharge pricing lacks invoice verification | open | 2026-08-18 |
| ARCH-01 | API responses use multiple envelopes | open | 2026-08-18 |
| ARCH-02 | Storage module contains dual provider branches | deferred | 2026-08-25 |
| ARCH-05 | Generation failures return HTTP 200 | monitoring | 2026-08-29 |
| ARCH-06 | Zustand store is oversized | deferred | 2026-08-25 |
| ARCH-07 | Admin dashboard component is oversized | deferred | 2026-08-25 |
| QUAL-01 | Video scaffolding is reasoned, not bake-off measured | open | 2026-08-18 |
| QUAL-02 | Eval harness has no fixtures or CI gate | open | 2026-08-18 |


Generation hard deadline change (local branch, not deployed): all started generation
worker operations share a 30-minute budget across provider I/O and result download.
Synchronous paid submits (Seedream, Gemini, OpenAI) and worker result downloads may use the
remaining budget (scheduler and API downloads keep their own fetch budgets); connects stay within 10 seconds and fail as unsubmitted, and status polls
and per-read download idle keep their per-request caps. Socket cancellation is cooperative.
Receipt-less stale recovery grants 31 minutes and still excludes live leases; admission/queue
snapshots count these running rows throughout. Runtime audit
REL-03 now checks survival beyond 270 seconds and expiry at 30 minutes. The diagnostic
code remains `queue_execution_deadline`; public copy attributes expiry to our time limit.
Cooperative interruption uses `queue_execution_cancelled` so shutdown does not falsely
claim the 30-minute time limit elapsed.
The Railway generation drain remains 120 seconds. A deploy or restart now lets a synchronous paid
provider call that is on the wire (no receipt yet) finish for up to 90 seconds before cancelling it;
anything longer, and any call still preparing, is interrupted. No new provider request starts after the stop;
best-of keeps the candidates that already finished. Release only after queued/running work has emptied.
Interruption incident, 2026-11-24 (629 `queue_execution_cancelled`, mostly Seedream 5.0 Pro): not a deploy.
PostgreSQL ran out of connections (max 30), the per-job lease heartbeat could not reconnect, and it cancelled a
healthy in-flight provider call about 10 seconds in. The heartbeat now retries on database errors and cancels
only after a full lease TTL without a renewal or when another owner holds the lease. A failure says
"nothing was sent and nothing was charged" only when no request had gone on the wire; otherwise it says the
provider may still have accepted it. A claimed paid job is never resubmitted automatically (one-shot paid-guard ledger).
Connection pooling (decided, not yet deployed): a transaction-mode PgBouncer (`infra/pgbouncer`, service `green-pgbouncer`)
in front of PostgreSQL for every service, per-service budgets summing to 18 per pooler instance, `max_connections` 45 planned (two overlapping pooler instances during a pooler redeploy, 3 reserved, 6 direct headroom), shorter idle
direct API connections, one shared lease-heartbeat connection per generation worker, an `application_name` and timeouts per
service, and a `db-connections` admin check and 80% scheduler log. Why, the sizing and the pooler-safety audit are in
`database-connections.md`; the audit-deploy stage and its rollback (unset `VEEVEE_DB_POOLER` per service) are in
`release-runbook.md`. Nothing is created in production by the change itself: the owner runs the rollout, and every
service stays on its direct URL until its variable is set.
This is offline regression evidence only, with no live provider acceptance or release.

Local validation: 92 targeted PostgreSQL tests passed for started deadlines, real
socket/TLS/DNS cancellation, execution persistence, provider diagnostics, capacity,
and worker shutdown. The broader generation/integration/admin suite exercised 656
tests and exposed a DNS pre-submission flag regression, corrected and covered by
that final passing targeted run. The undefined-name scan and `git diff --check`
passed. These checks used disposable PostgreSQL and fake providers; no deploy ran.
