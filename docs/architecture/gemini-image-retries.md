# Nano Banana 3 busy retries

Nano Banana 3 image generation and editing retry only complete HTTP 429 and 503
responses marked unbilled by the Gemini adapter. The default is three retries
(four total POSTs), with delays of 2, 5 and 12 seconds plus up to one second of
jitter. A provider RetryInfo delay is a minimum, including delays above one
minute. A delay that does not fit the original 30-minute execution deadline
ends with the existing busy failure and public copy.

The executor returns the job to `queued` with `next_poll_at`. It releases its
lease and worker slot instead of sleeping. Queue admission still applies on
every dispatch; delayed NB3 rows do not reserve fairness slots ahead of ready
work. The deadline starts at the first execution, not each retry.

`gemini_image_attempts` records every attempt, the original deadline, execution
contract hash, owning worker, response and next due time. Claiming an attempt
locks its generation. The POST consumes a durable `claimed` to `submitting`
fence before network I/O. Another attempt requires the preceding complete,
recorded unbilled response and its scheduled due time. A missing answer, crash,
timeout, billed 200 (including an empty image answer), other 4xx or ambiguous
5xx never authorizes a retry. A failed local persistence step never authorizes
one either.

The paid guard retains its original reservation and POST transitions for the
first attempt and all other models. Only a retry ticket backed by this journal
permits a subsequent NB3 POST. Each ticket can be consumed once; generation
leases and the atomic POST fence prevent concurrent submissions. The journal
inherits access through a row-level policy requiring visibility of the parent
generation. `generations.provider_responses` describes the latest outcome so
an earlier unbilled answer cannot hide a later billed or unknown outcome from
failure copy or spend accounting. Full history stays in the attempt journal.

Migration `generation.0017_gemini_image_attempt` is additive and must run through
the controlled migration release before promoting code that uses it. It does
not reset or rewrite existing jobs or the paid ledger. Startup accepts migration
count 107. No provider, pricing, infrastructure or environment changes are needed.

Regression coverage is in `backend/apps/generation/test_gemini_retry.py` and
`test_provider_throttle.py`, using disposable PostgreSQL and stubbed provider
responses. These tests prove queue and billing safety, not live provider capacity.
