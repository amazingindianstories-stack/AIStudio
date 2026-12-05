# ByteDance pricing: provider cost, user price and billing certainty

Veevee records two amounts on every generation. `cost_cents` is what the provider bills Veevee. `price_cents` is what
the user is charged: the cost plus a per-model margin, less any credit. Both are set by the backend. This page covers the ByteDance
models (BytePlus ModelArk Seedance and Seedream, and BytePlus OmniHuman). Other providers still price from the admin
pricing rows (`admin_dashboard.Pricing`).

## Rate table

`provider_rates` (`admin_dashboard.ProviderRate`) holds every BytePlus list price as data. Each row has:

- a provider model id;
- a component: video tokens, output image, input image or output second;
- a resolution and a video-input flag (video tokens only), or a pixel tier (`max_pixels`, output images only);
- a unit and a rate in US cents (fractions allowed);
- free units (Seedream 5.0 Pro's first input image);
- the moment the row takes effect, and a source URL.

Migration `admin_dashboard.0004` seeds the rates in force since launch, read from the BytePlus pricing pages on
2026-12-03.

`apps/generation/provider_cost.py` is the only code that reads the table. The quote, the enqueue estimate, settlement,
the billing resolver and the correction command all go through it. For each rate key it uses the latest row in force
at the job's own time (`submitted_at`, else `created_at`), so past costs never move.

When BytePlus changes a price, add one dated row in Admin, Pricing, "Add a dated rate" (`POST
/api/admin/provider-rates`). A row that has not taken effect can be withdrawn. A row already in force cannot be edited
or deleted. A ByteDance model with no rate is refused at quote time. It is never recorded as free.

The old ByteDance rows in `pricing` stay in the database for history. They are listed in
`default_pricing.SUPERSEDED`, hidden from the pricing editor, and refused by `POST /api/admin/pricing`.

## How a job is priced

- **Seedance** bills by tokens: `(input video seconds + output seconds) x width x height x 24 / 1024`.
  - Rates depend on the resolution and on whether a reference clip is attached.
  - A draft is billed at 480p.
  - The estimate uses the exact output size for the ratio (`seedance_specs.py`). An adaptive or unknown ratio uses
    the largest size at that resolution. A clip reserves the most input seconds the model accepts.
  - The estimate rounds up.
  - On completion, the cost is the provider's `usage.completion_tokens` at the job's rate, rounded half up once per
    job. For a best-of job, every rendered candidate is added. `provider_usage` keeps the token counts.
- **Seedream** bills each generated image at its pixel tier, plus each input image.
  - For 5.5, layer decomposition bills the base image and every layer, each at its own size.
  - The estimate holds the requested size at the requested output count (the layer maximum).
  - Settlement uses the response's `usage.generated_images` and per-image sizes, rounded half up.
- **OmniHuman** bills each output second at the rate table's per-second rate (7 cents, the BytePlus list price).

## User price

The user price is `max(cost + round_half_up(cost x margin_bps / 10000) - credit, 0)`. The margin is set per model in
`price_policies` (Admin, Pricing, "User price margins"). No row means a margin of 0, which is the current policy.

The `generation_user_price` trigger computes `price_cents` on every insert and on every change to `cost_cents`, the
margin or the credit. No code path can set a price apart from its cost; the only way to lower it is an audited credit
(below). Each row keeps the margin in force when it was created (`price_margin_bps`), so a later margin change never
reprices earlier work.

Rows from before the column have a null price. They are read as their cost (`cost_basis.PRICE`).

Quotes return both `costCents` (provider) and `priceCents` (user). Users and agents see and are capped on the price;
the admin dashboard shows both.

## Credits

A credit gives a user back part of what a job was charged, for example when Veevee delivered less than the user paid
for. It never touches `cost_cents`, which stays what the provider billed, so provider spend still matches the invoice.

- `generations.price_credit_cents` holds the credit (null means none). The trigger prices the row as
  `cost + margin - credit`, never below 0. Migration `generation.0016` adds the column, a check that a credit is
  positive, and the audit table.
- Every reader of the price counts the credited price at once: agent and board spend caps, admin price totals, the MCP
  `admin_spend_report` and the provider spend page's price column. Admin cost totals do not move. The library shows the
  credited price marked "credited", and its tooltip names the amount (`priceCreditCents` on the item).
- Deleting a credited job keeps its credited price in `deleted_generation_costs`.

Credits are given only with `manage.py credit_generation_prices`:

- `--input PATH` (or `-` for standard input) lists `<generation id> <cents>` per line. `--reason` (the incident) and
  `--actor` (who gives it) are required.
- It is a dry run by default. It prints the credit per user and why other lines were skipped.
- `--apply` writes, one row per transaction, and keeps one `generation_price_credits` row per credit: the reason, the
  actor, the price before and after, under the run's id.
- A malformed, zero or repeated line refuses the whole input. A job that already holds a credit, has been deleted, or is
  priced below its credit is skipped. Running the same input again credits nothing new.
- `--revert RUN_ID --apply` takes a run's credits back, leaving rows anyone has changed since. A reverted job can be
  credited again.

## Billing certainty (`cost_basis`)

| State | Meaning | Cost | Counted in spend caps |
|---|---|---|---|
| `estimated` | the job has not settled, or the provider reported no usage | estimate | yes |
| `reconciled` | computed from the usage the provider reported | exact | yes |
| `billed_failed` | the provider finished and billed, but Veevee failed afterwards (for example the download) | exact if usage was reported | yes |
| `not_billed` | certain the provider billed nothing | 0 | no |
| `billing_unconfirmed` | the provider may have billed; Veevee cannot tell | estimate | yes |
| `cancelled_before_submission` | cancelled before anything was sent | 0 | no |
| `cancelled_billing_unconfirmed` | cancelled after a task existed | estimate | yes |

A cost of zero is recorded only when non-billing is certain. For Seedance, that means:

- every task reported `failed` (ModelArk does not bill failed or moderated tasks);
- ModelArk refused the request with a 4xx other than 408;
- or the request never left Veevee.

`expired` and `cancelled` tasks stay unconfirmed, because BytePlus does not document whether they are billed.

The library shows "$0.00 · not billed" for free jobs and "≈$x.xx · unconfirmed" for unconfirmed ones
(`src/lib/cost-basis.js`).

Admin totals count succeeded jobs, plus failed or cancelled jobs the provider billed. Unconfirmed cost is summed apart.
Agent and board spend caps sum the user price of every row except `not_billed` and `cancelled_before_submission`.

## Billing resolver

The scheduler's `video_costs` slot runs every 15 minutes. It calls `maintenance.reconcile_video_costs` and
`services/cost_resolution.py`.

Each run asks ModelArk (get-task) about up to 20 unconfirmed Seedance rows from the last 15 days. A row is checked at
most once an hour. The run stops at the first provider error.

The poller records each job's task ids in `provider_usage.taskIds` when the job ends. When every task has finished:

- all tasks `failed`: the row becomes `not_billed` at 0;
- some tasks `succeeded` (with tokens) and the rest `failed`: the row becomes `billed_failed` at the reported tokens;
- otherwise the row is left as it is.

A row from before task ids were recorded that may have been a best-of is never settled.

## Deleted jobs

Deleting a generation writes its cost, price and basis to `deleted_generation_costs` in the same transaction. Agent
caps, the board AI monthly allowance, per-user admin totals and the MCP `admin_spend_report` keep counting it, with the
same rules as a live row. The Overview shows it apart, as cost on deleted jobs.

`GET /api/admin/provider-spend` (Admin, Pricing) sums recorded ByteDance cost by BytePlus product and by month in
UTC+8, the bill's own month, with deleted jobs included. `?format=csv` downloads the same data to check against the
invoice.

## Correcting earlier rows

`manage.py reconcile_generation_costs --before <epoch ms>` corrects rows written before this pricing.

- `--before` is required: the moment the new generation worker went live. Only rows created before it are read or
  written. Until then the old code was still pricing and settling jobs, also after the migrations had run, so the
  margin the trigger stamps does not tell old rows apart. The summary prints the cutoff.
- It is a dry run by default.
- `--apply` writes, one row per transaction, and keeps a before/after audit row per change in
  `generation_cost_adjustments`.
- `--revert RUN_ID --apply` restores a run, leaving rows anyone has changed since.

It changes a cost only when the new cost is certain:

- Seedance 2.5 1080p jobs reconciled at the 720p rate. ModelArk bills whole frames (width x height / 1024 tokens
  each). The stored cost narrows the reported tokens to less than one frame, so it pins the frame count. A row is
  repriced only when every frame count and output size consistent with its cost gives the same new cost.
- Seedream 5.5 outputs priced flat at the 1K rate, when every reference count and ratio consistent with the stored
  cost gives the same new cost.
- Failed jobs the provider certainly did not bill (set to 0, `not_billed`).
- Other failed ByteDance jobs keep their stored cents; only their basis changes, to `billing_unconfirmed`.

Seedance jobs that never reconciled (Seedance 2.0 always) keep the old per-second placeholder estimate. Their billed
cost is unknown, so no new estimate replaces it.

The summary counts what changed and why other rows were skipped. It runs on production only as a release step, after
the migrations and the new code are live.

## Staged deploy safety

Both migrations are additive: two tables with their seed, four nullable columns on `generations`, two record tables,
grants and a trigger.

Old code keeps working beside new code:

- it never reads the new columns;
- the trigger prices whatever it writes;
- the old pricing rows are still there for it.

Run the migrations, then deploy api, generation, scheduler, mcp and agent, then the frontend. The scheduler runs the
resolver and must be able to reach ModelArk; it already holds the key for video polling.

Migration `generation.0016` (credits) is additive too: one nullable column with no default, a check added `NOT VALID`
(no scan), the audit table with its grants, and the trigger replaced in place. Old code never writes a credit, so the
trigger prices its rows as before. It waits at most 5 s for its brief lock on `generations` and fails rather than queue
writers behind a long transaction; run it again if it does. New code reads the column, so migrate first, then deploy
api, generation, scheduler, mcp, agent and export; running old processes keep working, and the new launchers accept
106 migration rows (`deploy/legacy_config.py`).
