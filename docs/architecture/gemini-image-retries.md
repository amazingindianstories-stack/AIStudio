# Nano Banana 3 busy retries

Nano Banana 3 image generation and editing retry an HTTP 429 or 503 answer in
place, because those answers are unbilled and come back within seconds. This
covers both the generateContent path and the default Interactions session path
(the create POST of a new session or a follow-up turn; its GET, cancel and
DELETE requests are never retried this way). Other Gemini models still fail at
once with the busy state.

One helper, `post_retrying_busy` in the Gemini adapter
(`backend/apps/generation/providers/gemini.py`), serves both paths; the
Interactions adapter (`nb3_interactions.py`) uses it for its create POST. It
retries up to three times, waiting about 2, 5 and 12 seconds with up to 20%
jitter. A provider RetryInfo delay is a minimum. The waits together stay within 24
seconds and inside the job's execution deadline; a wait that does not fit
ends the job with the last busy answer and the existing busy copy. A worker
stop during a wait, or before the next POST goes on the wire, ends the same way.
When no earlier request of the job may have been billed, it ends at once and the
stop is not held for the shutdown drain; a best-of job whose earlier candidate
already succeeded keeps the drain, so that candidate can still complete the job.
A retry POST that provably never reached the provider (a DNS or connection
failure) also ends with the last busy answer.
The job stays `running` and keeps its worker slot while it waits.

The paid guard (`backend/apps/generation/services/paid_guard.py`) keeps one
`RESERVED` to `ATTEMPTING` claim per job and one `ATTEMPTING` to `SUBMITTING`
transition for the first POST. After that, a further POST is allowed only when
the adapter has recorded a complete, unbilled 429/503 answer to the POST in
flight, for a Nano Banana 3 job, at most three times. Each recorded answer
permits exactly one more POST. That ticket lives in the claim's in-memory state:
a billed 200 (including an empty image answer), another 4xx or 5xx, a timeout,
a lost answer or a crash never issues one, so the claim stays spent and today's
billing-unconfirmed handling applies. `generations.provider_responses` records
the final answer only, so a busy answer cannot hide a later billed outcome from
failure copy or spend accounting.

There is no schema change and no migration, so services can be promoted in any
order. No provider, pricing, infrastructure or environment changes are needed.

Regression coverage is in `backend/apps/generation/test_gemini_retry.py`, using
disposable PostgreSQL and stubbed provider responses. These tests prove the
retry and billing safety rules, not live provider capacity.
