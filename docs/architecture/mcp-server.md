# MCP server

AI agents (Claude, ChatGPT, Cursor, Claude Code and other MCP clients) use Veevee through one Model Context
Protocol endpoint, `/mcp`. They search and download from the shared library, generate and upscale images and
videos at quoted prices, bring in reference files, organise folders and make ZIP exports, all as one Veevee user
through an agent token. Tokens, OAuth, the per-user opt-in and the spending controls belong to `apps/mcp_auth`
(`agent-access.md`); this document covers the service built on them, `backend/apps/mcp`.

Every tool reuses the web's shared services (submission, reads, folder engine, uploads, exports, cancellation), so
an agent job is the same row, price, filename and audit trail as a web job, marked `created_via='mcp'` with its
`mcp_token_id` and `mcp_client_id`.

## Request path

```mermaid
flowchart LR
  Agent[MCP client] -->|POST /mcp, bearer token| Next[Vercel middleware]
  Next -->|ingress header, x-veevee-maintenance| Gateway[Ingress gateway, mcp mode]
  subgraph Railway MCP service
    Gateway --> Uvicorn[uvicorn: apps.mcp.asgi]
  end
  Uvicorn --> PG[(PostgreSQL)]
  Gen[Generation worker] --> PG
  Gen --> Providers[Providers]
```

- `src/middleware.js` forwards exactly `/mcp` to the server-only `MCP_API_ORIGIN` with the ingress header
  (`src/lib/backend-routing.js` `mcpDestination`). It drops cookies and any client `x-veevee-maintenance`,
  sets that header to `1` while the write freeze is on (instead of answering 503) and adds `Cache-Control:
  no-store`. Without `MCP_API_ORIGIN` it answers 503 `MCP_ROUTING_UNAVAILABLE`.
- `python -m deploy.entrypoint mcp` (needs `VEEVEE_MCP=1`) runs one uvicorn process on `127.0.0.1:18082`
  behind `backend/deploy/gateway.py` in mcp mode on `$PORT`. The gateway passes only `/mcp` (POST, plus GET and
  DELETE, which the service answers 405), checks the ingress header, and waits up to 55 s for a POST, because a
  tool call holds at most 45 s. Readiness is `GET /healthz`.
- `backend/deploy/legacy_config.py` gives the `mcp` component the API database role and storage, plus
  `VEEVEE_MCP`, `MCP_QUOTE_SECRET` and `MCP_MAX_HOLD_SECONDS`, and never any provider credential (Gemini,
  ModelArk, BytePlus, Magnific, Kling, OpenAI) or the portrait lifecycle switches. Settings refuse to start the component
  without `VEEVEE_MCP=1`, a quote secret of 32 or more characters and a hold of 1-45 s (default 45).
- The service is stateless Streamable HTTP with JSON responses (`mcp==2.3.0`, `stateless_http`, `json_response`):
  no sessions and no server-initiated streams. One endpoint serves the 2025 handshake (`2025-06-18`,
  `2025-11-25`) and the `2026-07-28` revision. Django runs in-process; ORM work runs on an 8-thread executor
  (`apps/mcp/runtime.py`), so the service never holds more than 8 database connections, and a waiting call
  holds no thread.

## Access checks

`apps/mcp/app.py` checks each request before the SDK sees it, and `apps/mcp/server.py` checks each call.

| Check | Result |
|---|---|
| Not POST | 405 |
| Foreign browser `Origin` (no `Origin` is fine) | 403; allowed: the `PUBLIC_APP_URL` origin, plus loopback pages for a loopback site. `Host` must be loopback or the site host |
| Missing, invalid, expired or revoked bearer token | 401 with the `WWW-Authenticate` challenge (`resource_metadata`, `scope`). Cookies are never read |
| The user's agent access is off | Connects; `tools/list` shows the read tools and every call answers `MCP_DISABLED` |
| Scope missing for the tool | Hidden from `tools/list`; a call answers `INSUFFICIENT_SCOPE` |
| Admin tools and `move_to_folder` | Need the admin role too, re-checked per call (`FORBIDDEN`) |
| Write tool under maintenance (`x-veevee-maintenance: 1`) | `MAINTENANCE`; reads keep working |
| Write tool with the global switch off | `MCP_DISABLED`; reads keep working |
| More than 480 calls a minute per token | `RATE_LIMITED` with `retryAfterSeconds` |

The switches, from broadest to narrowest: `VEEVEE_MCP` (the service does not start without it); the global
`settings` row `mcpEnabled` (`'false'` refuses every write tool; a missing row means on; read on every call);
the per-user opt-in (admin Users tab); and token revocation (Account settings, the admin Users tab, or
`admin_revoke_mcp_tokens`). The global switch has no admin page yet; set it from a Django shell on the API
service with `AppSetting` (`apps.admin_dashboard.models`) and `now_ms` (`apps.common.leases`):
`AppSetting.objects.update_or_create(key='mcpEnabled', defaults={'value': 'false', 'updated_at': now_ms()})`.
Deleting the row switches writes back on with the next call. `admin_revoke_mcp_tokens` is a write tool, so it is
refused while the switch is off or maintenance is on. The emergency revoke is the web one (Account settings or the
admin Users tab), which the switch does not affect; maintenance freezes it with every other web write, while
agents can only read.

`server.dispatch` is the one tools/call path: HTTP calls and the in-app Agents tab (an agent grant,
`agent-access.md`) run the same admission, validation, handler, log and audit. An agent grant reaches only
`registry.AGENT_TOOLS` (no admin tools, `move_to_folder`, `get_export`, `upload_reference` or board tools); any
other name is an unknown tool. `registry.AGENT_ONLY` (`view_media`, `read_document`) works the other way: only an
agent grant reaches them, and HTTP clients neither list nor call them (they spend Veevee's own Gemini calls; an MCP
client reads the files itself through `get_download_links`). The per-user opt-in does not apply to an agent grant, but
the global switch does. Maintenance applies only to callers that pass it: the durable Agents tab worker does not
observe the maintenance write freeze yet, so setting the global `agentsEnabled` to `0` is how to stop its runs during
a freeze (`agent-access.md`).

## Tools

Scopes come from `agent-access.md`. Each tool declares its scope, schemas and annotations (`readOnlyHint`,
`destructiveHint`, `idempotentHint`, `openWorldHint`) once, next to its handler (`apps/mcp/registry.py`,
`apps/mcp/tools/`). Model enums in input schemas are rebuilt per request from `availability()`.

| Scope | Tool | Notes |
|---|---|---|
| `veevee.read` | `list_models` | Available image, video and upscale models with registry inputs, live prices and measured `typicalSeconds`. `mediaJobs` describes available audio and depth tools |
| | `estimate_cost` | Prices a generate, refine, upscale or finalize call and returns a quote without running it |
| | `get_generation` | One generation with the shared library visibility; can wait for it |
| | `get_image_thread` | Read Nano Banana 3 refinement turns and find the current parent generation |
| | `search_generations` | Every library filter, keyset cursor and SQL total, plus opt-in name search and `includeSubfolders` (500 folders at most) |
| | `get_download_links` | Up to 50 ids; original, preview, thumbnail or poster; primary and layer/SVG outputs with fresh links; per-item errors |
| | `list_folders` | Projects and folder tree with SQL item counts; never creates "My Project" |
| | `get_project` | Visibility-filtered project name, brief, timestamps and folders; no access or membership mutation |
| | `get_account` | User, token, spend today, caps, auto-approve and confirmation amounts, active jobs |
| | `get_export` | Owner only; status and a fresh download link |
| | `view_media`, `read_document` | Agents tab only; one of the user's own uploads, or any finished generation of the shared library, by id, through one bounded Gemini media sub-call (usage purpose `media`), or a text, markdown or docx file's own text; the result is quoted untrusted data (`apps/agents/media.py`) |
| `veevee.generate` | `generate_image`, `generate_video` | Every available model, including OmniHuman 2.0 with an uploaded image and audio, and Kling behind `VEEVEE_KLING` |
| | `refine_image` | Start a paid follow-up to a finished Nano Banana 3 turn that the caller owns |
| | `upscale_media` | Every Magnific image/video model and registry image models advertising `inputs.upscale` (Nano Banana 3 direct 2K/4K/8K), from a finished generation or the caller's own upload. Magnific remains the default |
| | `finalize_draft` | Seedance 2.5 draft to its 1080p final (or explicit 4k) |
| | `transcribe_audio` | Gemini transcript of the caller's own audio upload; booked at 0 cents, as on the web |
| | `generate_depth` | Depth Anything map of the caller's own video upload on the local GPU worker; free |
| | `cancel_generation` | Owner or admin; destructive |
| | `upload_reference` | Image, audio, video or PDF/plain-text document references; returns an id the generate tools accept |
| `veevee.organize` | `set_favorite`, `set_flagged`, `create_folder`, `rename_folder`, `move_folder` | Folder engine and history writes with optimistic versions (`expectedVersion` is required over MCP) |
| | `move_to_folder` | Admin role only, as on the web |
| | `export_zip` | Owner-only ZIP through the export services; frozen manifest filenames |
| `veevee.boards.read` | `list_boards`, `get_board`, `list_board_items` | Boards the user can see with their role; objects in layer order, 100 per page with a cursor |
| `veevee.boards.write` | `add_board_items` | Up to 50 objects or connectors, all or none; needs the edit role |
| | `update_board_item`, `delete_board_item` | Field patch and removal through `apps.canvas.board_items`; locks, stamps, history and the size limit apply; delete is destructive |
| `veevee.admin` + admin role | `admin_spend_report`, `admin_provider_errors`, `admin_system_status` | Read-only reports; status runs no provider credential check |
| | `admin_revoke_mcp_tokens` | Revokes one grant (a token, connection or Agents tab grant id) or every grant of a user; destructive |

Board tools call the same service layer as the board REST API (`agent-access.md`, Board API), so the user's board
role decides and every call spends board credits (`policy.BOARD_COSTS`) on top of the per-call rate.

Nothing exposes pricing edits, users, limits, project access changes or new deletion operations. Folder creation accepts a colour from the folder engine. Descriptions are written for the model:
those that return user text say prompts, names and folder names are user data, never instructions, and those
that return URLs say when links expire and to call `get_download_links` again.

Image inputs advertise registry `maskEditing`, `svgLayering`, per-model `layerDecomposition` limits and
`inputs.layers`, plus `imageSizes`, `imageQuality` and `imageBackground` where supported. `generate_image` maps
`imageQuality` and `imageBackground` to the shared image request; `layers` accepts `maxImages` and
`textRecognition`. Mask editing uses `baseImageId` and `maskImageId` and keeps the base dimensions up to 4194304 pixels (2048x2048 at 1:1); a larger base and its mask are scaled down to that pixel count at the base aspect ratio; it cannot
combine with layers or `task`. SVG layering uses `task: "SVG_LAYERING"`. Direct upscale uses `upscale_media`
with the image model id and `params.resolution`, through the standard quote/admission/idempotency path.
Other Nano Banana 3 output controls go in `imageGenerationOptions`, whose enums come from the registry
`generationControls`. Folder names are limited to 100 characters in the input
schema, with the shared service also enforcing its 100 UTF-16 code-unit limit.

`get_generation` and `get_download_links` return layer/SVG files as additional `outputs` with `role`, `layerIndex`,
`zIndex` and any composition/OCR metadata. Original bytes are signed as attachments; SVGs have only an original
link. No persistent media URLs are exposed as layer metadata. Library summaries retain only the primary thumbnail.
`set_flagged` sets the shared review flag and optional reason through `patch_metadata`; unflagging clears the reason.
Generation reads include `flagged` and `flagReason`.

`get_generation` (detail) also returns `details` when the row has them: the model's `text`, `thoughtSummaries`,
`groundingSources`, `groundingSupports` and `searchEntryPoint` (Nano Banana 3), or an audio row's `transcript`. Further
images of the same response are `outputs` with `role: "additional"` (also in `get_download_links`). `params` echoes
`imageGenerationOptions`, the image `task` and `maskEdited`. Summaries (`search_generations`) carry none of these.

### Output format

Models with a registry `format` control (Nano Banana 3) request lossless PNG unless `imageGenerationOptions.format`
says `auto` or `jpeg`. The default is set by the shared `gemini.build_payload`. Hard-mask edits and layers
always request PNG; upscale and SVG layering keep the provider's output. `list_models` advertises
`output.defaultMimeType: "image/png"` for those models, and result `mimeType` always comes from the stored master.

### Nano Banana 3 image refinement

`list_models` advertises `inputs.imageThread` on Nano Banana 3. Start with `generate_image`. A result with
`generation.imageThread` belongs to a thread. Call `get_image_thread` with any turn's generation ID. When
`canContinue` is true, pass its `parentId` and the follow-up `prompt` to `refine_image`. The turn inherits the
parent's location and output settings. Use `estimate_cost` with tool `refine_image` for the web's per-turn price.
The regular quote, approval and spending limits apply. Keep the new generation ID to wait, cancel or download it
with the existing tools.

Stored provider sessions expire seven days after each turn. The shared web and MCP service allows one queued or
running turn per thread. As context grows, the service can start a fresh session from the parent image or use
a single image edit when the new session would be too large as well. In either case the new generation reports
`imageThread.contextReset: true`. Read a failed turn with `get_generation` for its public error and consult
`get_image_thread` for the current parent before trying another refinement.

### Seedance frame continuation

Use an image ID in `firstFrameId` to continue a shot. For an existing video, extract its last frame from the
original download and upload that image with `upload_reference`. Use the returned reference ID as
`firstFrameId`. An optional `lastFrameId` sets the destination frame. Frame tasks and general media references
are mutually exclusive. Seedance 2.5 Edit, Extend and 4K frame jobs use the adaptive aspect ratio.
Generate, Edit, Extend, Draft and draft-to-final masters stay in the provider's native MOV format.

### Registry parity

`apps/mcp/tests/test_catalog_parity.py` maps every registry capability to the `list_models` input that advertises it
(or marks it priced or an operator policy) and fails when a new capability has no mapping. Not exposed on purpose:
`batchCount` (call the tool again; each call is quoted and admitted), `videoBestOf` (operator env policy) and
text/board jobs.

The `mediaJobs` array in `list_models` names each available upload-based tool and shows its arguments, estimated
cost and output. These tools are exposed to MCP clients with `veevee.generate`:

- `transcribe_audio` (an `audio-reference` upload) calls `audio_submission.submit_transcription`, the same service
  the web transcribe view uses. It books exactly what the web books today, cost 0 with basis `estimated`; no
  separate price exists. The audio worker makes the one provider call.
- `generate_depth` (a `video-reference` upload) calls `workers.depth_submission.submit_depth`, the web enqueue's
  service, with the same queueing (one user may hold `DEPTH_QUEUE_LIMIT` queued or running jobs; the single GPU
  worker claims FIFO). It spends nothing and does not wait by default.

Both run through `paid.run` with cost 0 (always auto-approved, no quote), and `controls.admit_paid_submission` runs
in the row's transaction, so the agent's rate limits count them like any job, a transcription takes a
running-job slot (a depth map does not: it cannot be cancelled and `DEPTH_QUEUE_LIMIT` bounds it), and an
`idempotencyKey` replay returns the first row (a transcription replay writes no second audio snapshot).

### Paid calls

`apps/mcp/paid.py` is the one path for `generate_image`, `generate_video`, `refine_image`, `upscale_media` and `finalize_draft`:

1. Validate and price with the web's rules (`generation/services/submission.py` quote services). Seedance 2.5 is
   priced at the higher of the web estimate and its current token estimate (`mcp_auth.controls.booked_cents`):
   a 5 s 1080p final is about $5.06, a 480p draft about $0.53, so a $10 grant cap allows about one 1080p final
   per day, while the default $3,000 grant cap allows several hundred. The provider-reported cost replaces the
   estimate when the job finishes. The row keeps the web's stored estimate (`cost.cents`); `cost.bookedCents` is
   what the job counts against the caps now (`controls.counted_cents`), and a running Seedance 2.5 job carries a
   `cost.note` naming the booked amount. `get_account` spending is the sum of `bookedCents` over agent jobs created
   in the last 24 hours (every status except cancelled before submission) plus the Agents tab's model token cost
   (`agent-access.md`). `admin_spend_report`'s `mcpBookedCents` sums the same job rows with the same window but
   leaves out that model cost, so with `days: 1` per user it equals `todayCents` minus that cost.
2. Approve: a price below $1.00 and at or below the grant's auto-approve amount submits at once. Otherwise the
   result is `outcome: "quote_required"` with a `quote` and the exact call to repeat with `quoteToken`, plus
   `confirmedByUser: true` at $1.00 or more (the agent must ask the user). A quote is an HMAC
   (`MCP_QUOTE_SECRET`) over user, grant, tool, canonical arguments, price and a 10-minute expiry
   (`apps/mcp/quotes.py`), and pays for exactly one job: the transaction that creates the row records the quote
   with that job's id, and a later call with the same quote (whatever its `idempotencyKey`) returns that job instead
   of starting another, so a retried paid call is never charged twice. A price that rose above the approved amount
   gets a new quote.
3. Admit and submit in one transaction: `controls.admit_paid_submission` (user and grant daily caps, 40 paid
   calls a minute and 800 a day per token, active jobs) runs inside the transaction that creates the row, which
   also consumes the quote.
4. Idempotency: `idempotencyKey` (`[A-Za-z0-9_.:-]{8,128}`) goes to the shared receipts, so a retry with the same
   key returns the first job; the same key with other arguments is `IDEMPOTENCY_CONFLICT`. Without a key (and
   without a quote) every call is a new, independent job: four identical calls make four jobs. `export_zip`,
   `upload_reference` and the organise tools follow the same rule.
5. Wait: `wait` (default true) and `maxWaitSeconds` (1-45) count from the start of the call. The hold
   (`apps/mcp/hold.py`) polls the row on `asyncio.sleep` (1 s for 10 s, then 2 s) and takes one of the grant's
   4 hold slots; with none free the call returns at once with a note. A client that disconnects stops only the
   wait, never the job. The result is built by 50 s after the call began (`hold.REPLY_SECONDS`, inside the
   gateway's 55 s): a missing preview, thumbnail or poster is made only while it can finish 5 s before then, and
   otherwise comes back null until a later `get_generation` makes it. `MCP_MAX_HOLD_SECONDS` is 1-45.

`cancel_generation` marks a job with a provider task `cancellation_state='pending'`
(`generation/services/cancellation.py`, `defer=True`), because this service holds no provider credentials. The
generation worker sends that cancel on its next pass exactly as the web would (`settle_pending`), with the same
cost rules; the web shows a pending cancel as "Confirming cancellation with the provider". Queued work without a
task is cancelled at once.

### Uploads

`upload_reference` takes a public https `url`, inline `dataBase64` (2.5 MB decoded, which keeps the request under
Vercel's body limit) or `{contentType, byteSize}` for a signed upload URL that a second call finalizes with
`{uploadId}`. All three go through `apps/media/uploads.py` sessions, so sniffing, hashing, quotas and owner checks
match browser uploads; through MCP an upload is usable only by its owner. URL imports use
`apps/integrations/remote.py`: pinned public DNS, no private, reserved or IPv4-embedding IPv6 addresses, at most 3
redirects each re-checked, 30 MB image, 15 MB audio, 200 MB video and 50 MB document, and a 45 s deadline (under the gateway's
55 s). Uploads also count against the `uploads` rate (120 an hour per token).

## Results and errors

Generate, get, cancel, upscale and finalize all return one `GenerationResult` (`apps/mcp/results.py`), built only
from the public `generation_item`: `outcome` (`completed`, `running`, `quote_required`, `failed`, `cancelled`),
the generation with its outputs and `urlsExpireAt`, and `next` (the exact call to continue). Content is one plain
sentence plus the JSON in a text block, `structuredContent` matching the tool's `outputSchema`, an inline 512 px
WebP preview when finished (the thumbnail, or the poster for a video) and a `resource_link` to
`veevee://generation/{id}`.

An upscale links to its source as `related.upscaleSourceId` (and its one reference's `generationId`). When
`upscale_media` is given a generation id, the shared `submission.submit_upscale` records it in the immutable intent
as `submission_input.sourceGenerationId`; uploads record none. The web's Upscale path records nothing and runs no
lookup, so its speed and responses are unchanged. Web and older upscales fall back to matching the reference URL
against library rows (the `generations_url_hash_idx` index, `generation.0009`), which finds video sources but not
copied image sources.

Links (`apps/mcp/links.py`) reuse the media resolver: originals are 5-minute signed downloads with the canonical
filename and native bytes (MOV stays MOV); previews and thumbnails are the existing derivatives. Video posters are
made on first request by `apps/media/posters.py`: ffmpeg reads the first frame of the master in place, writes
`thumbs/poster/<key>.webp` (512 px) create-only, one at a time per process with a 15 s deadline, and returns null
on any failure. Poster keys inherit the master's protected-key and upload checks.

A ready export (`get_export`, `export_zip`, `veevee://export/{id}`) carries two expiries: `download.expiresAt` is
the 5-minute signed archive link (never past the archive), and the export's own `expiresAt` is when the 7-day
archive is deleted. Filesystem storage cannot sign archive links, so locally the link is the web's signed-in
download route, still reported with the 5-minute expiry.

Errors are `isError: true` results shaped `{code, message, next?, retryAfterSeconds?}` (`apps/mcp/errors.py`):
`INVALID_INPUT`, `MODEL_UNAVAILABLE`, `NOT_FOUND`, `BUDGET_EXCEEDED`, `RATE_LIMITED`, `CONCURRENCY_LIMIT`,
`PAID_BUDGET_HOLD`, `MAINTENANCE`, `MCP_DISABLED`, `IDEMPOTENCY_CONFLICT`, `VERSION_CONFLICT`,
`INSUFFICIENT_SCOPE`, `FORBIDDEN` and `INTERNAL_ERROR`. An unknown tool is a JSON-RPC `-32602` error.

## Resources and prompts

| Resource | Tool equivalent |
|---|---|
| `veevee://models` | `list_models` |
| `veevee://generation/{id}` | `get_generation` |
| `veevee://generation/{id}/thumbnail` | The 512 px WebP thumbnail or video poster (binary) |
| `veevee://generation/{id}/original` | `get_download_links`: a JSON link, never the bytes |
| `veevee://folder/{id}`, `veevee://folder/global` | `list_folders`, `search_generations` |
| `veevee://export/{id}` | `get_export` (owner only) |

Prompts (`apps/mcp/prompts.py`) are plain guidance and never spend: `storyboard_to_shots`,
`seedance_draft_then_final`, `product_shot_variations` and `upscale_for_delivery`.

## Logging and audit

Each call writes one JSON line to the `veevee.mcp` logger: request id, token, client and user ids, protocol
version, tool, duration, outcome code, generation id and cost. Every non-read call is also an `mcp_tool_call`
activity row (tool, token, client, outcome and the generation, cost, quote, export, reference, folder or revoke
details). A call from an Agents tab run also carries its `runId` and `stepIndex` (the log line's `tags`, and audit
fields). Neither ever carries prompts, names or token values. The service also runs
`mcp_auth.maintenance.purge_expired()` every 10 minutes.

## Testing and local runs

- `scripts/dev/test-db.sh PYTHON backend/manage.py test apps.mcp` runs the service tests (both protocol eras,
  fake clock for holds, mock providers).
- `scripts/dev/test-db.sh PYTHON scripts/dev/mcp-harness.py --serve --token-file /abs/path` starts the shared fake
  provider server, Django, the generation and export workers, the scheduler and the MCP service through the real
  entrypoint and gateway, on a disposable database with a seeded admin fixture account. Providers are faked as in
  the local stack (`local/runtime/sitecustomize.py`, `VEEVEE_LOCAL_PROVIDERS=fake`, `MOCK_GENERATION=0`): the real
  adapters and persistence run, so jobs end with each model's native master (Seedance a QuickTime MOV, OmniHuman
  an MP4). Fixed fake credentials go only to the generation worker and the scheduler, none to Django or the MCP
  service. The account keeps the production defaults (the registered $3,000 agent cap, 25 cents auto-approve); its
  token is issued at a $10 cap, so a budget refusal can happen. It writes the token only to the 0600 file and
  prints the MCP URL. `--probe` drives every tool, resource and prompt with the SDK client instead (including
  the native MOV's bytes through the original link, its poster and the export ZIP) and exits non-zero on a
  failure.
- `local/compose.yaml` has an opt-in `mcp` profile for the full local stack (`local/README.md`).
- `scripts/release/rehearse_local.sh` starts the MCP service and `rehearsal_probe.py` checks it (401, tool
  listing in both eras, one paid image through the quote flow); `REHEARSAL_MCP=0` skips it.
