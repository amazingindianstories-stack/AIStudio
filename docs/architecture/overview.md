# Architecture overview

Veevee is an internal image and video production application. Artists compose prompts with
references, generate images and videos through hosted providers, organise results in a
project/folder library, and export native masters.

```mermaid
flowchart LR
  Browser -->|same-origin /api| Next[Next.js on Vercel]
  Agent[MCP client] -->|/mcp, bearer token| Next
  Next -->|ingress header| Gateway[Ingress gateway]
  Next -->|ingress header| McpGateway[Ingress gateway, mcp mode]
  subgraph Railway Green
    Gateway --> API[Django API / gunicorn]
    McpGateway --> MCP[MCP service / uvicorn]
    MCP --> Pool
    Gen[Generation worker] --> Pool
    Export[Export worker] --> Pool
    Sched[Scheduler] --> Pool
    AgentW[Agent worker] --> Pool
    API --> Pool
    Pool[PgBouncer, transaction mode] --> PG[(PostgreSQL 18)]
  end
  Gen --> Providers[Gemini, Seedream, Seedance, Kling, OpenAI, Magnific, ...]
  AgentW -->|agent loop only| Gemini[Gemini]
  API -->|signs URLs| GCS[(GCS media bucket)]
  Browser -->|media bytes| GCS
  Gen --> GCS
  Export --> GCS
  Depth[External GPU depth worker] -->|/api/worker/depth/*| Gateway
```

## Runtime pieces

| Piece | Code | Notes |
|---|---|---|
| Frontend | `src/` | Next.js App Router, React, Zustand. `src/middleware.js` forwards `/api/*` requests to Django with the server-only ingress header, after enforcing the maintenance write freeze and answering `GET /api/maintenance` itself (see `operations/release-runbook.md`). It forwards `/mcp` to the MCP service (`MCP_API_ORIGIN`) with the maintenance state in a header. No route handlers and no backend credentials live here. |
| Ingress gateway | `backend/deploy/gateway.py` | Runs in front of gunicorn in the API service. Refuses requests without the ingress header and blocks non-allowlisted routes (see F-07 in `operations/status.md`). |
| API | `backend/config`, `backend/apps/*` | Django + DRF. Started by `python -m deploy.entrypoint api`. |
| MCP service | `apps/mcp` | The agent endpoint `/mcp`: one uvicorn process with Django in-process, behind the gateway in mcp mode, started by `python -m deploy.entrypoint mcp`. API database role, no provider credentials (`mcp-server.md`). |
| Generation worker | `apps/generation` (`generation_worker`) | Admission, provider submission, task receipts, polling and terminal state. Also renders board SVG, PSD and PDF files, one at a time per process (`../features/board-media.md`). |
| Export worker | `apps/exports` (`media_export_worker`) | Builds private ZIP archives from frozen manifests. |
| Agent worker | `apps/agents` (`agent_worker`) | Advances the Agents tab's durable runs (`agent_runs`): Gemini loop calls through the pinned agent transport and in-process tool calls as the user's agent grant, with leases, a step journal and resume. Started by `python -m deploy.entrypoint agent`; API database role, `GOOGLE_API_KEY` (or, on Vertex AI, the Application Default Credentials and variables in `../providers/vertex-ai.md`) as its only provider credential, `VEEVEE_AGENT_WORKER_SLOTS` runs at once (`agent-access.md`). Not deployed yet (`operations/status.md`). |
| Scheduler | `apps/workers` (`run_scheduler`) | Depth/video reconciliation, re-queueing agent runs whose worker stopped heartbeating, export, login-attempt, canvas save-record, board-history, 90-day board-notification and 30-day comment-notification cleanup, daily expired resumable-upload cleanup, hourly work-table due reminders, board notification Web Push, portrait janitor, expiry of Nano Banana 3 image sessions (`../providers/nano-banana-3.md`). |
| Depth worker | `depth-worker/` | Runs on a GPU machine and talks to the fenced depth HTTP protocol. |
| Connection pooler | `infra/pgbouncer`, `backend/config/db_profile.py` | Transaction-mode PgBouncer (service `green-pgbouncer`, private network) between every service and PostgreSQL, one alias and one server-connection budget per service, so the connection count cannot grow with replicas or worker slots. A service connects to it when `VEEVEE_DB_POOLER` is set and directly otherwise (the instant rollback). Budgets, sizing and the pooler-safety audit: `operations/database-connections.md`. |
| Database | `backend/apps/*/migrations` | One Django migration graph; production tables, roles and row-level security are described in `operations/status.md`. |

Which commit each Railway service runs, and its rollback target, is
recorded in `operations/status.md`. Releases follow `operations/release-runbook.md`.

## Backend apps (`backend/apps`)

| App | Responsibility |
|---|---|
| `authentication` | Sessions, passwords, login throttling, profile |
| `projects` | Projects, briefs and project roles |
| `library` | Folder tree, naming counters, filenames, idempotency receipts |
| `assets` | Material catalog, legacy and managed BytePlus portraits, face detection |
| `canvas` | Canvas boards, board roles and the effective-role check (`../features/board-roles.md`), their conflict-safe autosave (`canvas-board-sync.md`), board history (`../features/board-history.md`), board media, files and embeds (`../features/board-media.md`), board comments, notifications and Web Push (`../features/board-comments.md`), board "Create with AI" jobs (`board-ai.md`), and work tables behind cards and data widgets with their history and in-app board notifications (`work_tables.py`, `work_views.py`, `work_notifications.py`) |
| `agents` | Gemini tool-loop chat; the Agents tab's grants (`grants.py`, `agent-access.md`), durable runs (`runner.py`, `runs.py`, the `agent_worker` in `worker.py`), prompt design (`design.py`) and pinned-model loop transport (steps, design, media sub-calls, voice transcription and the Files API calls of large attachments) with its usage ledger (`loop_llm.py`), the library files it reads as Gemini parts (the user's own uploads, and any finished generation of the shared library) and the `view_media`/`read_document` sub-call (`media.py`); the composer's voice note endpoint, `POST /api/agent-conversations/<id>/transcribe` (raw audio, never stored; a paid initial route at the gateway, `AGENT_TRANSCRIBE`; client `src/lib/voice-note.js`, with documents staged as `document-reference` uploads by `src/lib/agent-attachments.js`); board AI text formats and the agent payload allowlists |
| `generation` | Enqueue, history and live updates, providers, prompting, worker execution |
| `exports` | ZIP manifests and the export worker |
| `workers` | Depth protocol, depth enqueue, scheduler |
| `media` | Storage, uploads, signed grants, downloads, audio transcription |
| `admin_dashboard` | Admin views, pricing (ByteDance provider rates and margins: `pricing.md`), settings, limits, status checks, provider error log (`/api/admin/errors`) |
| `mcp_auth` | Agent (MCP) access: hashed tokens, OAuth 2.1 server, per-user opt-in, spend and rate controls (`agent-access.md`) |
| `mcp` | The MCP server: tools, resources, prompts, quotes and holds over the shared services (`mcp-server.md`) |
| `common` | Middleware, leases, responses, health, activity log, tiered rate-limit policy (`ratelimit.py`), client address for rate limits (`client_address.py`: only an address the gateway vouched for with an HMAC proof counts; `X-Forwarded-For` and `X-Real-IP` are ignored, see status.md) |
| `integrations` | Model-free outbound HTTP: provider transport and request deadlines, BytePlus client, bounded remote media fetch, DNS resolver |

Provider failures are recorded once, in `generation/provider_errors.py`: every adapter keeps the provider's code,
message, blamed field, request id and task id (redacted, raw body capped at 4 KB) in `generations.provider_responses`
or a portrait asset's `receipt.lastError`. `generation/failure_copy.py` shows the user a plain sentence followed by
that exact detail, and the admin Errors tab reads the same records (older rows are parsed from their raw body).

Model switches (`VEEVEE_OMNIHUMAN`, `VEEVEE_KLING`, `VEEVEE_GEMINI_OMNI`, `VEEVEE_MAGNIFIC_UPSCALE`, `VEEVEE_OPENAI_IMAGE`) live in `generation/availability.py`:
submission refuses new jobs on an unknown, unoffered, retired or switched-off model (with or without the paid guard),
and signed-in `GET /api/auth/me` returns `availability.models` (registry ids of offered, unretired, switched-on models).
The frontend pickers filter the registry with it (`isModelAvailable`/`pickerModels`), so flipping a switch and
redeploying shows or hides a model.

Submission and library reads are services the views only adapt to HTTP, so other callers reuse them without
re-implementing a rule. `generation/services/submission.py` validates and queues image, video and upscale jobs,
finalizes drafts, and quotes image, video, upscale and finalize requests; agent callers also pass the row's origin
and an admission callback that runs in the creating transaction. A refusal carries the exact web status and body, and a
paid-guard refusal raises the typed `PaidBudgetHold`, which the web API answers as 409 through
`paid_guard.wrap_wsgi`. `generation/services/reads.py` serves library search and pages (keyset cursor), counts,
and single and batch generation reads; `library/services/folder_reads.py` serves the folder tree, ancestry and
children.

Board "Create with AI" jobs (`board-ai.md`) are generation rows: sticky notes run as a text job (`kind = 'text'`,
not library media) on the agent Gemini model and an image as an ordinary image generation, both under the same
admission, spend window, paid guard and idempotent submission.

Board formats (`src/lib/canvas/formats`, `backend/apps/canvas/formats.py`) are ordinary board nodes. Opening a board
contacts no outside origin; only an editor who opens a Draw.io diagram's editor loads `https://embed.diagrams.net`
(`../features/board-formats.md`).

`backend/testsupport` holds fake providers and the frozen historical Node outputs used as test
oracles. `backend/parity` pins current production behavior through seams the backend restructure
keeps unchanged (HTTP, gateway, entrypoint, command names, settings flags); its package docstring
lists the rules. `backend/deploy` holds the entrypoint, the gateway and the legacy configuration
reader.

## Repository layout

| Path | Contents |
|---|---|
| `backend/` | Django project, Dockerfile for every Railway service |
| `src/` | Next.js frontend |
| `tests/browser/` | Playwright specs run through Django by `scripts/dev/browser-harness.py` |
| `local/` | Full local stack (Docker Compose, fake providers, restored Green copy) |
| `scripts/release/` | Release gate, local rehearsal, Railway staging |
| `scripts/dev/` | Disposable test database runner, the browser harness and the MCP harness |
| `depth-worker/` | GPU depth worker |
| `infra/gcp/` | Media bucket CORS and lifecycle configuration |
| `infra/aws/` | S3 media bucket (GCS outage fallback): switch, IAM policy, CORS and the way back |
| `infra/pgbouncer/` | Connection pooler image, configuration template and one-time login-lookup SQL |
| `docs/` | This documentation |

## Project access

`Project.access` is `all` (default, preserves earlier visibility), `users` (the `project_access_users` list plus the
creator) or `admin`. `apps/projects/visibility.py` holds the single rule; admins always see every project. A hidden
project answers like a missing one (404 or an absent row) across projects, folders, library, history, counts, enqueue,
boards, assets, @tag asset pools, exports, downloads, `/api/media` keys (generation, reference, depth, board, talktrack, asset and
legacy `generated/` media, and their thumbnails), agent attachments and MCP.
A visibility check that fails (for example a database error) propagates rather than granting access. Changing access needs project owner or co-owner level, or admin.

## Layer decomposition

`imageLayers: {maxImages 2-100, textRecognition}` on a Seedream 5.5 image job (exactly one source image) calls the same
`images/generations` endpoint with `layer_decomposition`. On Nano Banana 3, `imageLayers: {maxImages 3-6}` adds a
decomposition instruction to the prompt and asks `generateContent` for PNG output; the first returned image is the base
and the rest are layers. The base image is the job's `url`; each PNG layer is stored under
`generations/{id}/layers/` and listed, with z-order and any bounding box or OCR, in `Generation.layers`. Cost is billed
per returned image: reserved at `maxImages` at admission, reconciled to the returned count on completion. Nano Banana 3's
`imageTask: SVG_LAYERING` stores its editable SVG the same way, as a single `image/svg+xml` layer beside the raster
master. A response with no raster image fails instead of storing the SVG as the master.
