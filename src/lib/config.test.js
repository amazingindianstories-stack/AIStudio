import test from "node:test";
import assert from "node:assert/strict";
import {
  DEFAULTS,
  DEPTH_ENCODERS,
  DEPTH_MODEL_NAME,
  MAX_REFERENCE_VIDEOS,
  SEEDANCE_20_MAX_REFERENCE_IMAGES,
  SEEDANCE_25_MAX_REFERENCE_IMAGES,
  SEEDANCE_20_MAX_REFERENCE_VIDEOS,
  SEEDANCE_25_MAX_REFERENCE_VIDEOS,
  MODELS,
  MODES,
  VIDEO_TASK_MODES,
  aspectRatiosForModel,
  durationsForModel,
  durationRangeForModel,
  isKlingImageModel,
  maxReferenceImagesForVideoModel,
  maxReferenceVideosForVideoModel,
  reconcileGenerationSettings,
  resolutionsForModel,
  supportsAudio,
  supportsDraftMode,
  supportsBitrateMode,
  supportsMaskEditing,
  supportsSvgLayering,
  upscaleResolutionsForModel,
  imageUpscaleModels,
  imageLayersRequest,
  supportsFirstFrameContinuation,
  supportsFirstLastFrame,
  supportsSeed,
  supportsVideoBestOf,
  supportsVideoEditExtend,
  supportsVideoReference,
} from "./config";
import { MODEL_REGISTRY, composerModel, getModelDefinition } from "./model-registry";

/**
 * `supportsAudio` decides whether the composer offers an audio toggle at all,
 * and the video route uses it to decide whether to honour the request. Getting
 * it wrong is silent in both directions — a false positive shows a control the
 * provider ignores, a false negative hides a capability the user is paying for
 * — so the substring traps get their own tests.
 */

test("BytePlus ModelArk Seedance is the audio-capable path", () => {
  assert.equal(supportsAudio("Seedance 2.0"), true);
  assert.equal(supportsAudio("Seedance 2.0 Mini"), true);
});

test("Higgsfield Seedance does NOT get an audio toggle", () => {
  // The trap this exists for: "Higgsfield Seedance 2.0" contains "seedance",
  // so a bare /seedance/ test would offer audio on a path whose MCP tools have
  // no audio parameter at all.
  assert.equal(supportsAudio("Higgsfield Seedance 2.0"), false);
  assert.equal(supportsAudio("Higgsfield Seedance 2.0 Mini"), false);
});

test("only Seedance 2.5 exposes Draft; direct Seedance models expose bitrate", () => {
  assert.equal(supportsDraftMode("Seedance 2.5"), true);
  assert.equal(supportsBitrateMode("Seedance 2.5"), true);
  for (const model of ["Seedance 2.0", "Seedance 2.0 Mini"]) {
    assert.equal(supportsDraftMode(model), false, model);
    assert.equal(supportsBitrateMode(model), true, model);
  }
  for (const model of ["Higgsfield Seedance 2.0", "Higgsfield Seedance 2.0 Mini", "Gemini Omni Flash 1.2"]) {
    assert.equal(supportsDraftMode(model), false, model);
    assert.equal(supportsBitrateMode(model), false, model);
  }
});

test("Omni video has no audio field either", () => {
  assert.equal(supportsAudio("Gemini Omni Flash 1.2"), false);
});

test("image models never claim audio support", () => {
  assert.equal(supportsAudio("Nano Banana Pro"), false);
  assert.equal(supportsAudio("Higgsfield Soul"), false);
});

test("matching is case-insensitive", () => {
  assert.equal(supportsAudio("seedance 2.0"), true);
  assert.equal(supportsAudio("HIGGSFIELD SEEDANCE 2.0"), false);
});

test("every model in the picker resolves without throwing", () => {
  // Cheap guard against a future model name landing in an undefined state.
  for (const m of MODELS) {
    assert.equal(typeof supportsAudio(m.name), "boolean", m.name);
  }
});

test("the native BytePlus video models accept audio references", () => {
  // "Seedance 2.0" and "Seedance 2.5" (both BytePlus direct). The BytePlus
  // mini SKU (dreamina-seedance-2-0-mini-260615) is registered and priced, but it
  // has never been added to MODELS. If a native mini is ever added to the picker this assertion should
  // be updated, not deleted.
  const capable = MODELS.filter((m) => supportsAudio(m.name)).map((m) => m.name);
  assert.deepEqual(capable, ["Seedance 2.0", "Seedance 2.5", "OmniHuman 2.0"]);
});

test("no image model is ever audio-capable", () => {
  for (const m of MODELS.filter((m) => m.kind === "image")) {
    assert.equal(supportsAudio(m.name), false, m.name);
  }
});

// ── reproducibility seed gating (Phase 3.1) ─────────────────────────────────
//
// Only the two probe/docs-confirmed request-side seed fields (Gemini/NBP,
// native BytePlus Seedance) return true — everything else is an explicit
// "no evidence either way" exclusion, not a tested-and-rejected claim. Same
// higgsfield-before-seedance substring trap as supportsAudio: "Higgsfield
// Seedance 2.0" contains "seedance" too.

test("Nano Banana Pro supports seed", () => {
  assert.equal(supportsSeed("Nano Banana Pro"), true);
});

test("native BytePlus Seedance supports seed", () => {
  assert.equal(supportsSeed("Seedance 2.0"), true);
  assert.equal(supportsSeed("Seedance 2.0 Mini"), true);
});

test("Higgsfield Seedance does NOT get seed, despite containing 'seedance'", () => {
  assert.equal(supportsSeed("Higgsfield Seedance 2.0"), false);
  assert.equal(supportsSeed("Higgsfield Seedance 2.0 Mini"), false);
});

test("Omni and Kling are explicitly excluded (no probe evidence either way)", () => {
  assert.equal(supportsSeed("Gemini Omni Flash 1.2"), false);
  assert.equal(supportsSeed("Kling Image 3.0"), false);
  assert.equal(supportsSeed("Kling Image 2.1"), false);
});

test("Higgsfield Soul (image) is not seed-capable", () => {
  assert.equal(supportsSeed("Higgsfield Soul"), false);
});

test("seed matching is case-insensitive", () => {
  assert.equal(supportsSeed("nano banana pro"), true);
  assert.equal(supportsSeed("SEEDANCE 2.0"), true);
  assert.equal(supportsSeed("HIGGSFIELD SEEDANCE 2.0"), false);
});

test("every model in the picker resolves supportsSeed without throwing", () => {
  for (const m of MODELS) {
    assert.equal(typeof supportsSeed(m.name), "boolean", m.name);
  }
});

// ── video best-of-N + frame-judge gating (Phase 3.2) ────────────────────────
//
// Scoped narrower than supportsSeed: it's a submission-shape decision (submit
// N provider tasks in parallel), not a provider-capability claim, so only the
// one video path this phase actually extended (native BytePlus) is true.

test("native BytePlus Seedance supports video best-of-N", () => {
  assert.equal(supportsVideoBestOf("Seedance 2.0"), true);
  assert.equal(supportsVideoBestOf("Seedance 2.0 Mini"), true);
  assert.equal(supportsVideoBestOf("Seedance 2.5"), true);
});

test("Higgsfield Seedance does NOT get best-of-N, despite containing 'seedance'", () => {
  assert.equal(supportsVideoBestOf("Higgsfield Seedance 2.0"), false);
  assert.equal(supportsVideoBestOf("Higgsfield Seedance 2.0 Mini"), false);
});

test("Omni is excluded — it has its own separate submission path", () => {
  assert.equal(supportsVideoBestOf("Gemini Omni Flash 1.2"), false);
});

test("image models are not video-best-of-N capable", () => {
  assert.equal(supportsVideoBestOf("Nano Banana Pro"), false);
  assert.equal(supportsVideoBestOf("Kling Image 3.0"), false);
});

test("video best-of-N matching is case-insensitive", () => {
  assert.equal(supportsVideoBestOf("SEEDANCE 2.0"), true);
  assert.equal(supportsVideoBestOf("HIGGSFIELD SEEDANCE 2.0"), false);
});

test("every model in the picker resolves supportsVideoBestOf without throwing", () => {
  for (const m of MODELS) {
    assert.equal(typeof supportsVideoBestOf(m.name), "boolean", m.name);
  }
});

// ── multi-shot chaining / first_frame gating (Phase 3.3) ────────────────────
//
// Same scope as supportsVideoBestOf: native BytePlus Seedance only. Weaker
// evidence grade than every other gate in this file — see the function's own
// doc comment (third-party tutorial, not official docs or a live probe).

test("native BytePlus Seedance supports first-frame continuation", () => {
  assert.equal(supportsFirstFrameContinuation("Seedance 2.0"), true);
  assert.equal(supportsFirstFrameContinuation("Seedance 2.0 Mini"), true);
  assert.equal(supportsFirstFrameContinuation("Seedance 2.5"), true);
});

test("Higgsfield Seedance does NOT get first-frame continuation, despite containing 'seedance'", () => {
  assert.equal(supportsFirstFrameContinuation("Higgsfield Seedance 2.0"), false);
});

test("Omni and image models are excluded from first-frame continuation", () => {
  assert.equal(supportsFirstFrameContinuation("Gemini Omni Flash 1.2"), false);
  assert.equal(supportsFirstFrameContinuation("Nano Banana Pro"), false);
});

test("every model in the picker resolves supportsFirstFrameContinuation without throwing", () => {
  for (const m of MODELS) {
    assert.equal(typeof supportsFirstFrameContinuation(m.name), "boolean", m.name);
  }
});

// ── first and last frame video generation ───────────────────────────────────

test("native BytePlus Seedance supports first-last frame generation", () => {
  assert.equal(supportsFirstLastFrame("Seedance 2.5"), true);
  assert.equal(supportsFirstLastFrame("Seedance 2.0"), true);
  assert.equal(supportsFirstLastFrame("Seedance 2.0 Mini"), true);
});

test("Higgsfield, Omni, and image models are excluded from first-last frame generation", () => {
  assert.equal(supportsFirstLastFrame("Higgsfield Seedance 2.0"), false);
  assert.equal(supportsFirstLastFrame("Gemini Omni Flash 1.2"), false);
  assert.equal(supportsFirstLastFrame("Nano Banana Pro"), false);
  assert.equal(supportsFirstLastFrame("Seedream 5.0 Pro"), false);
});

test("Seedream 5.0 Pro offers 1K, 1.5K, and 2K resolutions", () => {
  assert.deepEqual(resolutionsForModel("Seedream 5.0 Pro", "image"), ["1K", "1.5K", "2K"]);
});

// ── video-to-video gating ───────────────────────────────────────────────────

test("BytePlus Seedance is the video-reference path", () => {
  assert.equal(supportsVideoReference("Seedance 2.0"), true);
  assert.equal(supportsVideoReference("Seedance 2.0 Mini"), true);
});

test("Higgsfield Seedance does NOT accept a video reference", () => {
  // Same substring trap as supportsAudio: the Higgsfield names contain
  // "seedance", and its MCP has no video-reference parameter, so a bare
  // /seedance/ test would attach clips the provider silently drops.
  assert.equal(supportsVideoReference("Higgsfield Seedance 2.0"), false);
  assert.equal(supportsVideoReference("Higgsfield Seedance 2.0 Mini"), false);
});

test("Omni and image models take no video reference", () => {
  assert.equal(supportsVideoReference("Gemini Omni Flash 1.2"), false);
  assert.equal(supportsVideoReference("Nano Banana Pro"), false);
});

test("Seedance accepts video and audio references; OmniHuman accepts audio only", () => {
  // Both gate on the same thing — the native BytePlus path — so a future model
  // that diverges should be a deliberate edit, not an accident.
  assert.equal(supportsAudio("OmniHuman 2.0"), true);
  assert.equal(supportsVideoReference("OmniHuman 2.0"), false);
  for (const m of MODELS.filter((model) => model.id !== "omnihuman-2")) {
    assert.equal(
      supportsVideoReference(m.name),
      supportsAudio(m.name),
      `${m.name} disagrees between supportsAudio and supportsVideoReference`
    );
  }
});

test("the reference-clip caps match ModelArk's documented limits", () => {
  assert.equal(SEEDANCE_20_MAX_REFERENCE_VIDEOS, 3);
  assert.equal(SEEDANCE_25_MAX_REFERENCE_VIDEOS, 10);
  assert.equal(MAX_REFERENCE_VIDEOS, 10);
  assert.equal(maxReferenceVideosForVideoModel("Seedance 2.0"), 3);
  assert.equal(maxReferenceVideosForVideoModel("Seedance 2.0 Mini"), 3);
  assert.equal(maxReferenceVideosForVideoModel("Higgsfield Seedance 2.0"), null);
  assert.equal(maxReferenceVideosForVideoModel("Seedance 2.5"), 10);
  assert.equal(maxReferenceVideosForVideoModel("Gemini Omni Flash 1.2"), null);
});

test("Seedance reference-image caps match the ModelArk API", () => {
  assert.equal(SEEDANCE_20_MAX_REFERENCE_IMAGES, 9);
  assert.equal(SEEDANCE_25_MAX_REFERENCE_IMAGES, 30);
  assert.equal(maxReferenceImagesForVideoModel("Seedance 2.0"), 9);
  assert.equal(maxReferenceImagesForVideoModel("Seedance 2.0 Mini"), 9);
  assert.equal(maxReferenceImagesForVideoModel("Higgsfield Seedance 2.0"), 9);
  assert.equal(maxReferenceImagesForVideoModel("Seedance 2.5"), 30);
  assert.equal(maxReferenceImagesForVideoModel("Gemini Omni Flash 1.2"), 10);
});

// ── Kling image models ──────────────────────────────────────────────────────

test("Kling image models are in the picker and are image-kind", () => {
  const kling = MODELS.filter((m) => isKlingImageModel(m.name));
  assert.deepEqual(
    kling.map((m) => m.name),
    ["Kling Image 3.0", "Kling Image 2.1"]
  );
  for (const m of kling) assert.equal(m.kind, "image");
});

test("isKlingImageModel does not match other models", () => {
  for (const name of ["Nano Banana Pro", "Seedance 2.0", "Gemini Omni Flash 1.2"]) {
    assert.equal(isKlingImageModel(name), false, name);
  }
});

test("Kling gets neither audio nor a video reference", () => {
  // Both are video-only features; Kling here is images. The regexes must not
  // pick these up by accident.
  for (const m of MODELS.filter((m) => isKlingImageModel(m.name))) {
    assert.equal(supportsAudio(m.name), false, m.name);
    assert.equal(supportsVideoReference(m.name), false, m.name);
  }
});

test("Kling is offered 1K/2K only — 4K is the Omni model", () => {
  // Both models do 1K/2K with no reference attached; neither gets 4K (that is
  // the Omni model). 2.1 loses 2K only once a reference is attached — measured,
  // see the reference-conditional test below.
  assert.deepEqual(resolutionsForModel("Kling Image 3.0", "image"), ["1K", "2K"]);
  assert.deepEqual(resolutionsForModel("Kling Image 2.1", "image"), ["1K", "2K"]);
  // Unchanged for everything else.
  assert.ok(resolutionsForModel("Nano Banana Pro", "image").includes("4K"));
});

test("attaching a reference drops 2K for Kling 2.1 but not for 3.0", () => {
  // Four 2K text-to-image rows on 2.1 succeeded 2026-07-30 (refs=0); 2K with a
  // reference failed 2026-08-17 with `400 code 1201: resolution value '2k' is
  // not supported`. So this is about the reference, not the model.
  assert.deepEqual(resolutionsForModel("Kling Image 2.1", "image", true), ["1K"]);
  assert.deepEqual(resolutionsForModel("Kling Image 3.0", "image", true), ["1K", "2K"]);
  // Nothing else takes the flag into account.
  assert.deepEqual(
    resolutionsForModel("Nano Banana Pro", "image", true),
    resolutionsForModel("Nano Banana Pro", "image", false)
  );
});

test("Kling exposes its own aspect-ratio set, including 3:2 and 2:3", () => {
  const ars = aspectRatiosForModel("Kling Image 3.0", "image");
  for (const ar of ["1:1", "3:4", "4:3", "9:16", "16:9", "3:2", "2:3", "21:9"]) {
    assert.ok(ars.includes(ar), `missing ${ar}`);
  }
});

test("Nano Banana 2.1 is offered right after Pro with its documented controls", () => {
  // ai.google.dev/gemini-api/docs/models/gemini-nano-banana-2.1 (read 2026-10-16).
  const images = MODELS.filter((m) => m.kind === "image").map((m) => m.name);
  assert.equal(images.indexOf("Nano Banana 2.1"), images.indexOf("Nano Banana Pro") + 1);
  assert.equal(DEFAULTS.image.model, "Nano Banana Pro");
  assert.deepEqual(resolutionsForModel("Nano Banana 2.1", "image"), ["1K", "2K", "4K"]);
  assert.deepEqual(resolutionsForModel("Nano Banana 2.1", "image", true), ["1K", "2K", "4K"]);
  assert.deepEqual(aspectRatiosForModel("Nano Banana 2.1", "image"),
    ["1:1", "3:4", "4:3", "4:5", "5:4", "2:3", "3:2", "9:16", "16:9", "21:9"]);
  assert.equal(supportsSeed("Nano Banana 2.1"), true);
  assert.equal(supportsAudio("Nano Banana 2.1"), false);
  assert.equal(getModelDefinition("nano-banana-2-1").providerModelId, "gemini-nano-banana-2.1");
  assert.equal(getModelDefinition("Nano Banana 2.1").capabilities.maxReferenceImages, 14);
  assert.equal(getModelDefinition("Nano Banana Pro").providerModelId, "gemini-3-pro-image");
});

test("Nano Banana 3 is offered right after 2.1 with its documented controls", () => {
  const images = MODELS.filter((m) => m.kind === "image").map((m) => m.name);
  assert.equal(images.indexOf("Nano Banana 3"), images.indexOf("Nano Banana 2.1") + 1);
  assert.equal(DEFAULTS.image.model, "Nano Banana Pro");
  assert.deepEqual(resolutionsForModel("Nano Banana 3", "image"), ["1K", "2K", "4K", "8K"]);
  assert.deepEqual(resolutionsForModel("Nano Banana 3", "image", true), ["1K", "2K", "4K", "8K"]);
  assert.deepEqual(aspectRatiosForModel("Nano Banana 3", "image"),
    ["1:1", "3:4", "4:3", "4:5", "5:4", "2:3", "3:2", "9:16", "16:9", "21:9", "1:4", "4:1", "1:8", "8:1"]);
  assert.equal(supportsSeed("Nano Banana 3"), true);
  assert.equal(supportsAudio("Nano Banana 3"), false);
  assert.equal(getModelDefinition("nano-banana-3").providerModelId, "gemini-nano-banana-3");
  assert.equal(reconcileGenerationSettings("Nano Banana 3", "image", { model: "Seedream 5.0 Pro", aspectRatio: "1:1", resolution: "1.5K" }).resolution, "4K");
  assert.equal(reconcileGenerationSettings("Nano Banana 3", "image", { model: "Nano Banana 3", aspectRatio: "1:1", resolution: "8K" }).resolution, "8K");
  assert.equal(getModelDefinition("Nano Banana 3").capabilities.maxReferenceImages, 14);
});

test("Gemini Omni Flash 1.2 replaces Gemini Omni Flash in the picker with its documented controls", () => {
  // ai.google.dev/gemini-api/docs/models/gemini-omni-flash and /docs/omni (read 2026-10-18).
  const videos = MODELS.filter((m) => m.kind === "video").map((m) => m.name);
  assert.ok(videos.includes("Gemini Omni Flash 1.2"));
  assert.ok(!videos.includes("Gemini Omni Flash"), "the retired preview is not selectable");
  assert.equal(videos.indexOf("Gemini Omni Flash 1.2"), videos.indexOf("OmniHuman 2.0") + 1);
  const offered = MODELS.find((m) => m.name === "Gemini Omni Flash 1.2");
  assert.deepEqual(offered, { id: "gemini-omni-1-2-flash", name: "Gemini Omni Flash 1.2", kind: "video", badge: "NEW",
    hint: "Vertex AI Interactions API · 360p draft or 720p · 4-10s · 16:9/9:16 · sound from the prompt" });
  assert.equal(getModelDefinition("gemini-omni-1-2-flash").providerModelId, "gemini-omni-1.2-flash");
  assert.deepEqual(resolutionsForModel("Gemini Omni Flash 1.2", "video"), ["360p", "720p"]);
  assert.deepEqual(resolutionsForModel("Gemini Omni Flash 1.2", "video", true), ["360p", "720p"]);
  assert.deepEqual(aspectRatiosForModel("Gemini Omni Flash 1.2", "video"), ["16:9", "9:16"]);
  assert.deepEqual(durationsForModel("Gemini Omni Flash 1.2"), [4, 6, 8, 10]);
  assert.equal(durationRangeForModel("Gemini Omni Flash 1.2"), null);
  for (const gate of [supportsAudio, supportsSeed, supportsDraftMode, supportsBitrateMode, supportsVideoReference,
    supportsVideoEditExtend, supportsVideoBestOf, supportsFirstFrameContinuation, supportsFirstLastFrame]) {
    assert.equal(gate("Gemini Omni Flash 1.2"), false, gate.name);
  }
});

test("the retired Gemini Omni Flash keeps its definition for history and points at its replacement", () => {
  for (const key of ["Gemini Omni Flash", "gemini-omni-flash"]) {
    const retired = getModelDefinition(key);
    assert.equal(retired.name, "Gemini Omni Flash");
    assert.equal(retired.offered, false);
    assert.equal(retired.pricingKey, "Gemini Omni Flash");
    assert.equal(composerModel(key), "Gemini Omni Flash 1.2");
  }
  assert.deepEqual(durationsForModel("Gemini Omni Flash"), [4, 6, 8]);
  assert.equal(composerModel("Gemini Omni Flash 1.2"), "Gemini Omni Flash 1.2");
  assert.equal(composerModel("Seedance 2.5"), "Seedance 2.5");
  assert.equal(composerModel("unknown"), "unknown");
  // Every retired model names a replacement that is offered and of the same kind.
  for (const model of MODEL_REGISTRY.filter((m) => m.retiredFor)) {
    const replacement = getModelDefinition(model.retiredFor);
    assert.equal(replacement.offered, true, model.name);
    assert.equal(replacement.kind, model.kind, model.name);
  }
});

test("Higgsfield is no longer offered in the picker", () => {
  // Removed from the UI on 2026-07-30 while the backend stays. If a Higgsfield
  // entry ever comes back this should be a deliberate edit.
  assert.equal(
    MODELS.some((m) => /higgsfield/i.test(m.name)),
    false
  );
});

test("every picker model has a unique id and name", () => {
  assert.equal(new Set(MODELS.map((m) => m.id)).size, MODELS.length);
  assert.equal(new Set(MODELS.map((m) => m.name)).size, MODELS.length);
});

test("defaultsAreOfferedModels: every DEFAULTS model is in the picker", () => {
  // The invariant that broke when Higgsfield was removed from MODELS while
  // DEFAULTS.video.model still named it: the composer then sat on a model the
  // picker could not display, and generations still routed to that provider.
  for (const kind of ["image", "video"] ) {
    const name = DEFAULTS[kind].model;
    const entry = MODELS.find((m) => m.name === name);
    assert.ok(entry, `DEFAULTS.${kind}.model "${name}" is not in MODELS`);
    assert.equal(entry.kind, kind, `DEFAULTS.${kind}.model "${name}" is not a ${kind} model`);
  }
});

// ── Depth-map worker ─────────────────────────────────────────────────────

test("depthDefaultIsOfferedModel: DEFAULTS.depth.model matches the one kind='depth' MODELS entry", () => {
  assert.equal(DEFAULTS.depth.model, DEPTH_MODEL_NAME);
  const entry = MODELS.find((m) => m.kind === "depth");
  assert.ok(entry, "no MODELS entry has kind='depth'");
  assert.equal(entry.name, DEPTH_MODEL_NAME);
  // Exactly one — a second depth entry would be ambiguous, since the
  // composer has no model picker for this mode to disambiguate with.
  assert.equal(MODELS.filter((m) => m.kind === "depth").length, 1);
});

test("MODES includes depth alongside image/video", () => {
  assert.ok(MODES.some((m) => m.id === "depth" && m.enabled));
});

test("DEPTH_ENCODERS: default (DEFAULTS.depth.resolution) is a valid encoder", () => {
  assert.ok(DEPTH_ENCODERS.includes(DEFAULTS.depth.resolution));
  assert.deepEqual(DEPTH_ENCODERS, ["vits", "vitb", "vitl"]);
});

// ── Seedance 2.5 ─────────────────────────────────────────────────────────

test("Seedance 2.5 is in the picker as a video model", () => {
  const entry = MODELS.find((m) => m.name === "Seedance 2.5");
  assert.ok(entry, "Seedance 2.5 is not in MODELS");
  assert.equal(entry.kind, "video");
});

test("Seedance 2.5 supports an explicit 4k option", () => {
  assert.deepEqual(resolutionsForModel("Seedance 2.5", "video"), ["480p", "720p", "1080p", "4k"]);
});

test("Seedance 2.5's aspect-ratio picker keeps its six ratios and offers no adaptive button", () => {
  assert.deepEqual(aspectRatiosForModel("Seedance 2.5", "video"), ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]);
});

test("Seedance 2.0 keeps its own resolution set unaffected by the 2.5 branch", () => {
  assert.deepEqual(resolutionsForModel("Seedance 2.0", "video"), [
    "480p",
    "720p",
    "1080p",
  ]);
});

test("Seedance 2.5 allows durations up to 30s", () => {
  const durations = durationsForModel("Seedance 2.5");
  assert.equal(Math.max(...durations), 30);
  assert.equal(Math.min(...durations), 4);
});

test("Seedance 2.0 keeps its 15s cap unaffected by the 2.5 branch", () => {
  assert.equal(Math.max(...durationsForModel("Seedance 2.0")), 15);
});

test("durationRangeForModel gives Seedance 2.0/2.5 a continuous bounded range, not an enum", () => {
  assert.deepEqual(durationRangeForModel("Seedance 2.0"), { min: 4, max: 15, step: 1 });
  assert.deepEqual(durationRangeForModel("Seedance 2.5"), { min: 4, max: 30, step: 1 });
  assert.deepEqual(durationRangeForModel("Seedance 2.0 Mini"), { min: 4, max: 15, step: 1 });
});

test("durationRangeForModel is null for true-enum providers (Higgsfield/Omni)", () => {
  // The substring trap this codebase keeps hitting: Higgsfield model names
  // also contain "seedance", so a bare /seedance/i test would wrongly hand
  // it a continuous range its MCP doesn't support.
  assert.equal(durationRangeForModel("Higgsfield Seedance 2.0"), null);
  assert.equal(durationRangeForModel("Gemini Omni Flash 1.2"), null);
});

test("only Seedance 2.5 supports Edit/Extend", () => {
  assert.equal(supportsVideoEditExtend("Seedance 2.5"), true);
  assert.equal(supportsVideoEditExtend("Seedance 2.0"), false);
  // The substring trap this codebase keeps hitting: Higgsfield names also
  // contain "seedance". supportsVideoEditExtend's exact-name match must not
  // fall for a hypothetical "Higgsfield Seedance 2.5" the way a bare
  // /seedance/i test would.
  assert.equal(supportsVideoEditExtend("Higgsfield Seedance 2.0"), false);
  assert.equal(supportsVideoEditExtend("Gemini Omni Flash 1.2"), false);
});

test("Seedance 2.5 is audio- and video-reference-capable like 2.0", () => {
  assert.equal(supportsAudio("Seedance 2.5"), true);
  assert.equal(supportsVideoReference("Seedance 2.5"), true);
});

test("VIDEO_TASK_MODES always starts with generate", () => {
  // The default every model that isn't Seedance 2.5 is permanently on.
  assert.equal(VIDEO_TASK_MODES[0], "generate");
  assert.deepEqual(VIDEO_TASK_MODES, ["generate", "edit", "extend"]);
});

test("each DEFAULTS combination is valid for its own model", () => {
  // A default aspect ratio / resolution / duration the model doesn't accept is
  // silently dropped by restoreComposerDraft, so catch it here instead.
  for (const kind of ["image", "video"] ) {
    const d = DEFAULTS[kind];
    assert.ok(
      aspectRatiosForModel(d.model, kind).includes(d.aspectRatio),
      `${d.model} does not offer ${d.aspectRatio}`
    );
    assert.ok(
      resolutionsForModel(d.model, kind).includes(d.resolution),
      `${d.model} does not offer ${d.resolution}`
    );
  }
  assert.ok(
    durationsForModel(DEFAULTS.video.model).includes(DEFAULTS.video.duration),
    `${DEFAULTS.video.model} does not offer ${DEFAULTS.video.duration}s`
  );
});

test("image and video composer defaults use the cinematic 21:9 aspect ratio", () => {
  assert.equal(DEFAULTS.image.aspectRatio, "21:9");
  assert.equal(DEFAULTS.video.aspectRatio, "21:9");
});

test("a model switch keeps a valid ratio and resolution and clamps an invalid one", () => {
  const model = DEFAULTS.image.model;
  const kept = reconcileGenerationSettings(model, "image", { model, aspectRatio: "16:9", resolution: "4K" });
  assert.deepEqual(kept, { aspectRatio: "16:9", resolution: "4K" });
  const ratios = aspectRatiosForModel(model, "image");
  const resolutions = resolutionsForModel(model, "image");
  const clamped = reconcileGenerationSettings(model, "image", { model, aspectRatio: "7:3", resolution: "8K" });
  assert.deepEqual(clamped, { aspectRatio: ratios[0], resolution: resolutions[resolutions.length - 1] });
  // Every picker model resolves to a ratio and resolution it offers.
  for (const name of MODELS.filter((model) => model.kind === "image").map((model) => model.name)) {
    const { aspectRatio, resolution } = reconcileGenerationSettings(name, "image", DEFAULTS.image);
    assert.ok(aspectRatiosForModel(name, "image").includes(aspectRatio), name);
    assert.ok(resolutionsForModel(name, "image").includes(resolution), name);
  }
});

test("Nano Banana 3 exposes capability-driven mask editing, upscale resolutions, and layering", () => {
  assert.equal(supportsMaskEditing("Nano Banana 3"), true);
  assert.equal(supportsMaskEditing("Nano Banana 2.1"), false);
  assert.equal(supportsSvgLayering("Nano Banana 3"), true);
  assert.equal(supportsSvgLayering("Nano Banana 2.1"), false);
  assert.deepEqual(upscaleResolutionsForModel("Nano Banana 3"), ["2K", "4K", "8K"]);
  assert.deepEqual(upscaleResolutionsForModel("Nano Banana 2.1"), []);
  assert.ok(imageUpscaleModels(null).some((m) => m.name === "Nano Banana 3"));
  assert.deepEqual(imageLayersRequest("Nano Banana 3", { enabled: true, maxImages: 30, textRecognition: true }), { maxImages: 6 });
});
