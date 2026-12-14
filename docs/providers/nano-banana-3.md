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

The resolution selector adds 8K. 8K is only ever an explicit choice: when a model switch must replace an unsupported resolution, the composer falls back to 4K. Custom dimensions override both the selected preset and aspect ratio, and omit `imageConfig.aspectRatio` on the wire. 8K uses `streamGenerateContent` with the existing bounded transport and job deadline, with a 256 MiB response limit (the guide's largest 8K PNG is about 155 MB before base64). There is no automatic retry of an ambiguous paid request.

`imageReferenceFiles` contains READY video/document upload references. Admission rechecks upload state, actor and MIME type. The supported file interface takes PDF/plain text and MP4/MOV/WebM videos, with up to ten videos and 100 MiB total, so the inline request fits the 2 GB generation worker beside an 8K response. MCP exposes these through `documentReferenceIds` and `videoReferenceIds`, which take `upload_reference` ids only (not library generations); `upload_reference` also accepts PDF and plain-text documents. Existing image references remain unchanged.

Every Nano Banana 3 job is charged the enqueue estimate in estimator cents from the admin Pricing rows; provider token usage never replaces it, and the Gemini spend window keeps its units. The `Nano Banana 3` row keeps the existing 1K/2K/4K tier factors and adds the published 8K token ratio. Custom output uses the 1K or 2K pixel tier. Search adds the `Nano Banana 3 · search` row once per enabled search type; Google chooses the query count, so the charge stays an estimate. Transparency and thinking do not change the estimate, matching the earlier Nano Banana rows, which exclude thinking and input tokens.

Documentation checked 2026-12-14:

- [Generation and custom dimensions](https://docs.cloud.google.com/gemini/platform/models/capabilities/image-generation)
- [Transparency](https://docs.cloud.google.com/gemini/platform/models/capabilities/transparent-images)
- [Grounding request and attribution](https://docs.cloud.google.com/gemini/platform/models/tools/grounding/grounding-with-google-search)
- [Model limits and image token tiers](https://docs.cloud.google.com/gemini/platform/models/gemini/nano-banana-3)
- [Pricing](https://cloud.google.com/model-garden/pricing)

Live provider acceptance is pending. Local checks use mock providers and disposable PostgreSQL; they establish application request, storage, UI and attribution contracts, not real provider availability.

## API coverage boundaries

This change implements the image generation request controls and the existing `generateContent` workflow, using `streamGenerateContent` for 8K. It does not implement native Interactions session chaining/retention or its retrieve/cancel/delete lifecycle, provider Batch submission, Count Tokens, or direct provider-to-GCS output delivery. Standard/Priority/Provisioned Throughput configuration remains an infrastructure concern; this change administers none of it. These documented surfaces remain open coverage items, rather than implied support through a different transport. The file-upload UI accepts the common video formats listed above, not every video MIME type in the model reference.
