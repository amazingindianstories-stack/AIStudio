# Nano Banana 3 generation controls

Nano Banana 3 uses the pinned `gemini-nano-banana-3` Vertex model on `global`. Capabilities in the Python and JavaScript registries determine which controls appear. Existing models keep their controls and defaults.

The composer and MCP `generate_image` accept `imageGenerationOptions`. Options are validated before a job is stored and saved in its immutable `submissionInput.generationOptions` snapshot. Edit and retry restores them.

| Option | Values |
| --- | --- |
| `dimensions` | `{width, height}`, whole pixels, 262144 to 4194304 total pixels, ratio 1:8 to 8:1 |
| `automaticAspect` | Boolean; omit the provider aspect ratio |
| `thinkingLevel` | `MINIMAL`, `MEDIUM`, `HIGH`; omission keeps Google's default |
| `search` | `off`, `web`, `image`, `webAndImage` |
| `format` | `auto`, `png`, `jpeg`; omitted means PNG (`imageOutputOptions.mimeType` is sent as `image/png`), `auto` sends nothing and lets the provider choose |
| `compressionQuality` | 0 to 100, JPEG only |
| `personGeneration` | `ALLOW_ALL`, `ALLOW_ADULT`, `ALLOW_NONE` |
| `prominentPeople` | `ALLOW_PROMINENT_PEOPLE`, `BLOCK_PROMINENT_PEOPLE` |
| `mediaResolution` | `MEDIA_RESOLUTION_LOW`, `MEDIA_RESOLUTION_MEDIUM`, `MEDIA_RESOLUTION_HIGH`, `MEDIA_RESOLUTION_ULTRA_HIGH` |
| `responseMode` | `image`, `textAndImage` |
| `includeThoughts` | Boolean; request summaries when available |
| `maxOutputTokens` | Whole number from 1 to 65536 |
| `systemInstruction` | Optional generation instructions, at most 10000 characters |
| `youtubeUrl` | One public HTTPS YouTube video URL |

`imageBackground` accepts `auto`, `opaque`, or `transparent`. Transparent output pins PNG. JPEG plus a transparent background is refused, and switching to transparency in the composer selects PNG. Masters retain provider bytes; no sharpening or preview conversion replaces an NB3 master. Display derivatives retain alpha. Additional returned image parts appear in image details. Response text is kept only when `responseMode` is `textAndImage`, thinking summaries only with `includeThoughts`, and grounding only with `search`; a request whose only option is the default `auto` background keeps none. These result details, grounding included, stay out of library lists, realtime updates and the client cache: the detail view reads them on open from `GET /api/history?ids=<id>&detail=1`, which takes one id and the same session and project visibility as the list. Grounding source links use the containing page URL returned by Google, including image-search attribution. Google's Search Suggestions (`groundingMetadata.searchEntryPoint.renderedContent`) are stored with the result and shown beside the sources, as Google's grounding terms require. The markup is rendered only in an `<iframe srcdoc>` sandboxed with `allow-popups` alone (no scripts, no same origin), so its links open in a new tab and it never enters the app DOM.

The resolution selector adds 8K. 8K is only ever an explicit choice: when a model switch must replace an unsupported resolution, the composer falls back to 4K. Custom dimensions override both the selected preset and aspect ratio, and omit `imageConfig.aspectRatio` on the wire. New image sessions use background Interactions with inline delivery, and single-turn 8K requests use `streamGenerateContent`; both keep the existing bounded transport and job deadline, with a 256 MiB response limit (the guide's largest 8K PNG is about 155 MB before base64). There is no automatic retry of an ambiguous paid request.

`imageReferenceFiles` contains READY video/document upload references. Admission rechecks upload state, actor and MIME type. The supported file interface takes PDF/plain text and MP4/MOV/WebM videos, with up to ten videos and 100 MiB total, so the inline request fits the 2 GB generation worker beside an 8K response. MCP exposes these through `documentReferenceIds` and `videoReferenceIds`, which take `upload_reference` ids only (not library generations); `upload_reference` also accepts PDF and plain-text documents. Existing image references remain unchanged.

Every Nano Banana 3 job is charged the enqueue estimate in estimator cents from the admin Pricing rows; provider token usage never replaces it, and the Gemini spend window keeps its units. The `Nano Banana 3` row keeps the existing 1K/2K/4K tier factors and adds the published 8K token ratio. Custom output uses the 1K or 2K pixel tier. Search adds the `Nano Banana 3 · search` row once per enabled search type; Google chooses the query count, so the charge stays an estimate. Transparency and thinking do not change the estimate, matching the earlier Nano Banana rows, which exclude thinking and input tokens.

Documentation checked 2026-12-14:

- [Generation and custom dimensions](https://docs.cloud.google.com/gemini/platform/models/capabilities/image-generation)
- [Transparency](https://docs.cloud.google.com/gemini/platform/models/capabilities/transparent-images)
- [Grounding request and attribution](https://docs.cloud.google.com/gemini/platform/models/tools/grounding/grounding-with-google-search)
- [Model limits and image token tiers](https://docs.cloud.google.com/gemini/platform/models/gemini/nano-banana-3)
- [Pricing](https://cloud.google.com/model-garden/pricing)

Live provider acceptance is pending. Local checks use mock providers and disposable PostgreSQL; they establish application request, storage, UI and attribution contracts, not real provider availability.

## Stateful image refinement

New image generations retain a native Vertex Interactions receipt (`store: true`, `background: true`, inline output). The detail view shows the thread, its separately priced turns, and, to the image owner, a follow-up composer; admins also see the thread and its Delete action, and other viewers see neither. The panel polls only while a turn is queued or running. A request with reference images or `@asset` mentions and no advanced control can set a face judge, so it keeps its existing `generateContent` best-of (`FACE_BEST_OF`) and face judge and is not an interaction-session root: the paid guard fixes the provider endpoint when the job is queued, before assembly can tell whether a face is present. Its first follow-up starts a new session that sends the chosen image with the instruction, and later follow-ups chain from that session as usual. Direct upscales, mask edits and layers stay single-turn on `generateContent`. Each follow-up inherits the preceding successful turn's output controls and enters the ordinary image submission, idempotency, pricing, paid-tool registration, admission and spending guards. Only the worker submits the paid create request. Its receipt is saved before retrieval, and a worker restart retrieves the accepted interaction instead of creating another. One turn may be in flight per thread. Follow-ups send the new instruction and `previous_interaction_id`, without re-uploading ancestor images or reconstructing thought signatures. Configuration is repeated because the provider does not inherit it.

A chained retrieval returns every ancestor turn's inputs and outputs inline (reference images, video and document references, a sent image), so a follow-up chains only while the whole history stays retrievable. When a turn completes, the worker records the size of its chained retrieval, which already includes everything the provider echoes. At submission, before pricing and admission, the follow-up's worst-case inline output is estimated from its resolution or custom dimensions (the guide's largest 8K PNG scaled by area, or uncompressed RGBA, plus base64). A follow-up chains while the parent's recorded size plus that output stays within the 256 MiB response limit less a 32 MiB margin for the new turn's text and thoughts; a parent without a recorded size never chains. Otherwise it starts a new session that sends the thread's current image with the instruction, the same path as a face-judged root. When even that new session could not be retrieved, as with an 8K follow-up of an 8K turn, the follow-up runs as a single `generateContent` turn with the current image as input; it stays in the same thread, and its own follow-up continues the same way from its image. If a follow-up's retrieval still proves too large, it fails with "This image session grew too large to continue. Your next refinement will start a fresh session from this image." and its parent records that route as oversize: the next follow-up from that image is never retried the same way, but starts a new session seeded with the image (or, when a seeded session was the route that proved too large, a single `generateContent` turn). The composer stays available. The thread panel is unchanged.

Each interaction expires seven days after its provider `created` time. The generation retains its own application thread and parent ids, provider receipt and expiry; a queue-time expiry check prevents submission against an expired parent. Google independently copies ancestor history into each child: an earlier turn's deletion or expiry does not prevent continuing a still-retained child. Existing single-turn generations have no fabricated interaction receipt. Mask/layer requests keep their existing single-turn execution path, including SVG layering, which the provider documents as single-turn only. A first turn whose retrieval still exceeds the 256 MiB response limit (for example, with large references) fails with a message to start a new image, rather than repeating the oversized poll until the job deadline. The accepted turn keeps its cost.

Cancel uses the existing generation cancellation protocol and the native interaction cancel endpoint. The API marks the turn as cancelling and sends only the cancel request, within the existing 45-second cancellation budget; it never retrieves the chained interaction. The generation worker, which already polls the turn, observes and confirms the terminal state. A completed result wins a cancellation race and remains available to the worker. Cancellation never assumes a refund. Thread deletion is admin-only, like history deletion, and records the same `delete` activity for each removed turn. It deletes every provider interaction copy, retains accounting tombstones and keeps immutable local media for existing references. A provider deletion failure answers 502 and retains every local row for retry. Ordinary history deletion also removes that turn's provider copy under the same thread lock, with the same 502 on provider failure. Every fifteen minutes the scheduler clears the usable expiry of expired local session rows, preserving the local images and history. It makes no provider request (it has no Vertex identity): Google deletes each stored interaction itself seven days after creation. Read-only viewer mode rejects these writes and does not start the scheduler.

Lifecycle documentation checked 2026-12-14:

- [Interactions guide, retention, lifecycle and NB3 wire format](https://docs.cloud.google.com/gemini/platform/models/capabilities/interactions/developer-guide)
- [Interactions reference, steps, citations and search suggestions](https://docs.cloud.google.com/gemini/platform/reference/models/interactions-api)

Mock-provider tests cover chaining, expiry, retrieval/resume, cancellation, deletion, pricing/admission/idempotency, the previous-schema upgrade and the follow-up component. Live provider acceptance remains pending.

## API coverage boundaries

Image generation supports native Interactions session chaining/retention and retrieve/cancel/delete lifecycle, alongside the existing single-turn `generateContent` workflow. Provider Batch submission, Count Tokens, and direct provider-to-GCS output delivery remain out of scope. Standard/Priority/Provisioned Throughput configuration remains an infrastructure concern; this change administers none of it. These documented surfaces remain open coverage items, rather than implied support through a different transport. The file-upload UI accepts the common video formats listed above, not every video MIME type in the model reference.
