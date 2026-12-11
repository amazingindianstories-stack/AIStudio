# Working on Veevee

Read `AGENTS.md` first. `docs/architecture/overview.md` maps the services and code;
`docs/operations/status.md` is the current production record (what runs where, incidents, owner
approval gates). Nothing in a local session authorizes deploys, pushes, production data access
or live provider calls; the owner approves each one.

## Current architecture

Next.js and React own the interface, Zustand owns client state, and `src/middleware.js` forwards
same-origin `/api` requests to Django with a server-only ingress header, after enforcing the
maintenance write freeze and serving its status; it forwards `/mcp` to the MCP service. Vercel holds
`DJANGO_API_ORIGIN`, `GOAL4_PRIVATE_INGRESS_SECRET`, optional `MCP_API_ORIGIN` and optional server-only
`GLOBAL_CONFIG` (or `EDGE_CONFIG`); no database, storage, provider or session-signing secrets.

Railway Green runs the Django API behind `backend/deploy/gateway.py`, plus the generation worker,
export worker and scheduler, all started by `python -m deploy.entrypoint <component>` from
`backend/Dockerfile`. `docs/operations/status.md` records the commit and deployment each service
runs and its rollback target. The agent (MCP) server `apps/mcp` runs as `python -m deploy.entrypoint mcp` with the API database
role and no provider keys (`docs/architecture/mcp-server.md`); status.md records whether it is deployed.
The Agents tab's durable runs advance in the `agent` worker (`python -m deploy.entrypoint agent`, API database role,
`GOOGLE_API_KEY` (or, on Vertex AI, the existing ADC service account) only; run lifecycle in `docs/architecture/agent-access.md`); status.md records whether it is deployed.
Magnific image/video upscaling is behind `VEEVEE_MAGNIFIC_UPSCALE`,
Kling images behind `VEEVEE_KLING` (`KLING_API` on the generation worker only).
The single managed migration graph is under `backend/apps/*/migrations`; PostgreSQL only.

Image/video enqueue endpoints persist queued requests and durable references. The
`generation_worker` owns admission, execution, task receipts, provider polling and terminal
state. `GET /api/generate/video/status` is a read-only resync. `media_export_worker` builds
private archives using frozen manifest filenames. `run_scheduler` reconciles depth/video work,
cleans login attempts and expired exports, and runs the portrait janitor, with database slot
leases and startup catch-up. External GPU depth workers use the fenced depth HTTP protocol.

Each Green production policy lives in its owning app, behind the same flags, read at call time:
lease namespaces in `apps/common/leases.py`, naming namespaces in `apps/library/services/naming.py`,
read-only pricing in `apps/admin_dashboard/queries.py`, ByteDance provider cost and user price in
`apps/generation/provider_cost.py` and `cost_basis.py` (`docs/architecture/pricing.md`), export admission in `apps/exports/admission.py`,
the paid guard in `apps/generation/services/paid_guard.py`, and the portrait lifecycle in
`apps/assets/portrait_lifecycle.py` (with `portrait_registration.py` and `portrait_remote_delete.py`).
Nothing patches another module at startup.

## Commands

- Frontend: `npm test`, `npm run lint`, `npm run build`.
- Backend on a throwaway PostgreSQL 18.6 with an allowlisted environment:
  `scripts/dev/test-db.sh PYTHON backend/manage.py test backend` (or an app label).
- Browser suite through Django: `scripts/dev/test-db.sh PYTHON scripts/dev/browser-harness.py`.
- Whole stack locally: `local/veevee.sh up|user|frontend` (see `local/README.md`). Run
  `local/veevee.sh user` only from one checkout; it resets the shared local admin password.
- Release qualification: `scripts/release/release_gate.sh <commit>` and
  `scripts/release/rehearse_local.sh <commit>`; staging refuses a commit without both passes.

`PYTHON` needs `backend/requirements.txt` (with `backend/constraints-qualified.txt`). Native runs
need Docker, Node 22+, ffmpeg and libvips. `.github/workflows/ci.yml` (manual runs only) mirrors the release gate; `scripts/ci-local.sh` runs the same steps locally.

## Behavior that must remain intact

- Seedance 2.5 outputs native MOV for all task modes, including Draft/finalization.
  Final/High are defaults; explicit artist choices remain authoritative. Preserve
  native bytes and container/MIME/filename through individual and ZIP downloads.
- Session cookies remain DB-validated, versioned, renewed and revocable. Keep
  endpoint-specific machine token and signed media/export grant boundaries.
- ByteDance list prices live only in the dated `provider_rates` table; a price change is a new row, never an edit.
  Record a zero cost only when the provider certainly did not bill; otherwise keep the estimate as
  `billing_unconfirmed`. The user price is derived from the cost by the database trigger; only an audited
  credit (`manage.py credit_generation_prices`) lowers it, and never the cost.
- Gemini spend admission is separate from concurrency. Its configured budget is
  in the application's estimator cents; do not reinterpret it as provider USD.
  Empty-window forward progress and per-user fairness must survive changes.
- Persist accepted external task IDs before further submissions. A partial
  best-of failure must retain accepted work and prorate cost. Cancellation or
  storage failure must not cause a duplicate billed submission.
- Provider payloads, reference order, tags, timing, errors and cost rules need
  exact tests. Missing credentials do not select mock success. Explicit offline
  fixtures do not prove live provider acceptance.
- Preserve protected storage namespaces, bounded fetches, original master bytes,
  separate thumbnails, and native MOV download fallback when a browser cannot
  decode the master. Do not trade master quality for preview compatibility.
- Library scopes are indexed server queries. Keep `(created_at, id)` keysets,
  favorite timestamps, project/global unsorted distinctions and SQL aggregates.
  Never replace totals with the length of a loaded page.
- Frontend cache patches must update every cached scope; do not delete/reinsert
  keys while iterating a live Map. Infinite-scroll appends must not reshuffle
  existing cards. Preserve masonry append stability and buffered live arrivals.
- Canvas graph normalization, UTF-16 size limits, undo grouping, keyboard focus,
  upload grants and autosave behavior are contract-sensitive. Domain services
  live in `backend/apps/canvas`; pure editing geometry stays in the frontend.
- Folder/naming operations preserve IDs, hierarchy, optimistic versions,
  idempotency, serial counters and existing frozen export filenames.
