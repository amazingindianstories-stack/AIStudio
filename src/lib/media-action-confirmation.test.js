import assert from "node:assert/strict";
import test from "node:test";
import { MEDIA_ACTION_COPY, mediaActionCopy, regenerateActionKind } from "./media-action-confirmation.js";

test("every risky media shortcut has explicit confirmation copy", () => {
  assert.deepEqual(Object.keys(MEDIA_ACTION_COPY).sort(), [
    "addFavorite",
    "cancelGeneration",
    "cloneToComposer",
    "continueShot",
    "deleteAsset",
    "deleteGeneration",
    "deletePortrait",
    "deletePortraitGroup",
    "downloadOriginal",
    "editPrompt",
    "editRetry",
    "finalizeDraft",
    "finalizeDraft4k",
    "loadChainEdit",
    "regenerate",
    "regenerateWithSameSeed",
    "removeFavorite",
    "retryTextToVideo",
  ]);
  for (const copy of Object.values(MEDIA_ACTION_COPY)) {
    assert.ok(copy.title);
    assert.ok(copy.description);
    assert.ok(copy.confirmLabel);
  }
});

test("only permanent deletion confirmations use destructive styling", () => {
  assert.equal(mediaActionCopy("deleteGeneration").destructive, true);
  assert.equal(mediaActionCopy("deleteAsset").destructive, true);
  assert.equal(mediaActionCopy("deletePortrait").destructive, true);
  assert.equal(mediaActionCopy("deletePortraitGroup").destructive, true);
  assert.equal(mediaActionCopy("retryTextToVideo").destructive, undefined);
});

test("only confirmations that send a write are blocked during maintenance", () => {
  const blocked = Object.keys(MEDIA_ACTION_COPY).filter((kind) => mediaActionCopy(kind).maintenanceWrite === true).sort();
  assert.deepEqual(blocked, [
    "addFavorite",
    "cancelGeneration",
    "deleteAsset",
    "deleteGeneration",
    "deletePortrait",
    "deletePortraitGroup",
    "finalizeDraft",
    "finalizeDraft4k",
    "regenerate",
    "regenerateWithSameSeed",
    "removeFavorite",
    "retryTextToVideo",
  ]);
});

test("retrying a tagged-mask chain step confirms a composer load, not a paid generation", () => {
  const step = { id: "step-2", maskChain: { rootId: "step-1", index: 1, tag: "Sky" } };
  for (const kind of ["regenerate", "regenerateWithSameSeed"]) {
    const copy = mediaActionCopy(regenerateActionKind(step, kind));
    assert.equal(copy.confirmLabel, "Load");
    assert.match(copy.description, /^Loads this edit back into the composer/);
    assert.doesNotMatch(copy.description, /paid/);
    assert.equal(copy.maintenanceWrite, undefined);
    assert.equal(copy.informational, true);
  }
  assert.equal(mediaActionCopy(regenerateActionKind({ id: "plain" })).confirmLabel, "Generate again");
  assert.deepEqual(Object.keys(MEDIA_ACTION_COPY).filter((kind) => MEDIA_ACTION_COPY[kind].informational), ["loadChainEdit"]);
  assert.equal(mediaActionCopy(regenerateActionKind({ id: "plain" }, "regenerateWithSameSeed")).confirmLabel, "Regenerate");
});

test("unknown media action kinds fail loudly", () => {
  assert.throws(() => mediaActionCopy("unknown"), /Unknown confirmed media action/);
});
