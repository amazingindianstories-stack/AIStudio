import test from "node:test";
import assert from "node:assert/strict";
import { referenceVideoLimits } from "./config";
import { measureVideoDuration, referenceVideoProblem, sentVideoIndexes, withVideoDurations } from "./video-duration";

const notes = (...durations) => durations.map((duration, i) => ({ name: `clip-${i}.mp4`, ref: `/api/media/uploads/video-reference/${i}`, duration }));

test("only Seedance 2.5 carries a reference-video total", () => {
  assert.deepEqual(referenceVideoLimits("Seedance 2.5"), { totalMax: 30 });
  for (const model of ["Seedance 2.0", "Seedance 2.0 Mini", "Higgsfield Seedance 2.0", "Gemini Omni Flash 1.2"]) {
    assert.equal(referenceVideoLimits(model), null, model);
  }
});

test("clips longer in total than the provider accepts are refused with the total and the rule", () => {
  // Production, 2026-12-02: 26.0 s + 26.04 s, refused by the provider at "<= 30.2".
  assert.deepEqual(referenceVideoProblem("Seedance 2.5", notes(26, 26.041667), "@vid1 then @vid2"), {
    message: "The reference videos add up to 52.0s. Seedance 2.5 accepts at most 30s of reference video in total. Trim or remove a clip.",
  });
  assert.match(referenceVideoProblem("Seedance 2.5", notes(10, 10, 10.3)).message, /^The reference videos add up to 30\.3s\./);
  assert.match(referenceVideoProblem("Seedance 2.5", notes(31)).message, /^The reference videos add up to 31\.0s\./);
});

test("clips within the total or the provider tolerance pass", () => {
  assert.equal(referenceVideoProblem("Seedance 2.5", notes(15, 15)), null);
  assert.equal(referenceVideoProblem("Seedance 2.5", notes(20, 10.15)), null);
  assert.equal(referenceVideoProblem("Seedance 2.5", notes(...Array(10).fill(3))), null);
  assert.equal(referenceVideoProblem("Seedance 2.5", []), null);
});

test("only the clips the prompt sends are summed, like the worker's resolve_references", () => {
  assert.deepEqual(sentVideoIndexes("shot", 3), [0, 1, 2]);
  assert.deepEqual(sentVideoIndexes("@vid3 cut to @VID1 and @vid3", 3), [0, 2]);
  assert.deepEqual(sentVideoIndexes("@vid9 and @vid1x", 2), [0, 1]);
  assert.equal(referenceVideoProblem("Seedance 2.5", notes(26, 26), "follow @vid2 only"), null);
  assert.match(referenceVideoProblem("Seedance 2.5", notes(20, 5, 20), "@vid3 cut to @vid1").message, /^The reference videos add up to 40\.0s\./);
});

test("unknown lengths are left to the server unless the measured clips already pass the total", () => {
  assert.equal(referenceVideoProblem("Seedance 2.5", notes(25, undefined)), null);
  assert.equal(referenceVideoProblem("Seedance 2.5", [{ name: "Video 1", ref: "/a" }]), null);
  assert.match(referenceVideoProblem("Seedance 2.5", notes(undefined, 16, 16)).message, /^The reference videos add up to 32\.0s or more\. /);
});

test("other models keep their own limits", () => {
  assert.equal(referenceVideoProblem("Seedance 2.0", notes(26, 26)), null);
  assert.equal(referenceVideoProblem("Higgsfield Seedance 2.0", notes(60)), null);
});

test("measuring outside a browser reports an unknown length; restored clips are measured once", async () => {
  assert.equal(await measureVideoDuration("/api/media/uploads/video-reference/x"), null);
  const measured = { name: "a.mp4", ref: "/a", duration: 12 };
  const calls = [];
  const out = await withVideoDurations([measured, { name: "Video 2", ref: "/b" }], async (ref) => { calls.push(ref); return 26; });
  assert.deepEqual(calls, ["/b"]);
  assert.deepEqual(out, [measured, { name: "Video 2", ref: "/b", duration: 26 }]);
});
