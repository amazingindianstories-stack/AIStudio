# Seedance 2.5 4K

Seedance 2.5 (`dreamina-seedance-2-5-260628`) accepts the explicit resolution
`4k`. Generate and draft finalization continue to default to 1080p; Draft
continues to require 480p. Other models' resolution choices are unchanged.

## Provider contract

Verified read-only on 2026-11-29 against BytePlus's current
[model catalog](https://ai.byteplus.com/ark/region:ap-southeast-1/docs/model-list),
[task API](https://ai.byteplus.com/ark/region:ap-southeast-1/docs/create-video-generation-task-api.md)
and [pricing](https://ai.byteplus.com/ark/region:ap-southeast-1/docs/model-pricing)
(updated 2026-11-28). The older docs.byteplus.com indexed pricing snapshot still
said 4K was unsupported; the current ModelArk reference supplies the rates below.

4K supports Generate, Edit, Extend, first-frame and first/last-frame generation,
and draft-to-final. Draft itself rejects 4K. Text/reference generation supports
16:9, 4:3, 1:1, 3:4, 9:16, 21:9 or adaptive. Edit, Extend and frame tasks require
adaptive aspect ratio; the source determines the output ratio. Explicit
incompatible ratios are refused before enqueue instead of silently ignored.

| Ratio | 4K dimensions |
| --- | --- |
| 16:9 | 3840 x 2160 |
| 4:3 | 3326 x 2494 |
| 1:1 | 2880 x 2880 |
| 3:4 | 2494 x 3326 |
| 9:16 | 2160 x 3840 |
| 21:9 | 4398 x 1886 |

Output is 24 fps, 10-bit HEVC, native MOV. Generation durations are 4-30 seconds;
Edit uses automatic duration to preserve the source length. Draft finalization
reuses the source's prompt, references, ratio, duration, audio and seed. The API
reference specifies no additional 4K bitrate restriction. Existing High defaults
and explicit bitrate/audio choices are preserved. Original downloads and storage
remain byte-preserving; no preview conversion or master recompression is added.

## Estimates and reconciliation

Published 4K rates are $4.70 per million tokens without video input and $2.90
with video input. The documented estimate is
`(input seconds + output seconds) * width * height * 24 / 1024` tokens.
A five-second 16:9 output without video input is about $4.568, rounded up to
457 cents for enqueue. Unknown/adaptive ratios reserve the largest documented
pixel count; video input reserves thirty input seconds. The video-input estimate
is also at least the same output's no-video-input estimate. Estimates read the
same configured 4K price rows as reconciliation, falling back to the published
rates. MCP bookings hold the stored 4K estimate and the paid guard uses the
same conservative estimate; the limited paid guard retains its
existing doubled reservation and minimum hold.

Final billing uses provider-reported total tokens at the resolution-specific
rate, with separate configurable 4K price rows and published fallback rates for
workers that have not read newly added default rows. Lower-resolution pricing
is unchanged. Estimates are not a guarantee or maximum provider invoice.

The provider's video-input minimum-consumption floors are linked through a
login-protected Lark table and were **not verified**. No floor values are
invented. The owner must check those floors before deployment and confirm the
estimate/hold is sufficient for the account's actual billing rules.

## Deployment and acceptance

No schema migrations or migration-count changes. Affected services: Django API,
generation worker, MCP and agent processes that price/submit calls, and the
Next.js frontend. Roll out compatible backend services before exposing 4K in
the frontend. This additive change does not require a no-overlap pause. Follow
the release runbook's existing release-specific drain requirements.

Rollback: stop new 4K submissions and drain all queued/running 4K jobs, including
draft finals, before restoring previous backend/frontend images. Older workers
hardcode draft finalization to 1080p, so do not roll them back underneath queued
4K finals. Stored originals need no conversion or data rollback.

No paid provider calls are part of automated validation. Before deployment, the
owner should verify the account's 4K availability and minimum floors, then run
an explicitly approved short 4K native-MOV smoke (Generate and draft-to-4K final;
include Edit/Extend if used). Check actual resolution, 10-bit HEVC, audio/bitrate
choices, provider token cost, original download hashes and playback. Synthetic
provider output is contract evidence only, not live 4K acceptance.

Run the release gate and local rehearsal for the exact reviewed head. Re-run
both on the merged main commit before any production promotion. Merge and
deployment remain owner actions.
