import assert from "node:assert/strict";
import test from "node:test";
import { taggedMaskQuoteRequest } from "./tagged-mask";

const base = { mode: "image", model: "Nano Banana 3", prompt: "Recolour", aspectRatio: "1:1", resolution: "1K", batchCount: 2,
  currentUser: { id: "u1" }, imageMask: { baseImage: "data:image/png;base64,AAAA",
    regions: [{ tag: "Shirt", instruction: "Blue", mask: "data:image/png;base64,BBBB" }, { tag: "Hat", instruction: "Red", mask: "data:image/png;base64,CCCC" }] } };

test("a single untagged mask or another mode needs no tagged quote", () => {
  assert.equal(taggedMaskQuoteRequest({ ...base, imageMask: { baseImage: "b", mask: "m" } }), null);
  assert.equal(taggedMaskQuoteRequest({ ...base, mode: "video" }), null);
});

test("the quote request carries tags and instructions but never mask bytes", () => {
  const request = taggedMaskQuoteRequest(base);
  assert.equal(request.batch, 2);
  assert.deepEqual(request.body.imageMask.regions.map(({ tag, instruction }) => [tag, instruction]), [["Shirt", "Blue"], ["Hat", "Red"]]);
  assert.ok(!request.key.includes("BBBB") && !request.key.includes("AAAA"));
});

test("the quote key changes with the instructions so a stale estimate cannot authorise a changed edit", () => {
  const edited = { ...base, imageMask: { ...base.imageMask, regions: [{ ...base.imageMask.regions[0], instruction: "Green" }, base.imageMask.regions[1]] } };
  assert.notEqual(taggedMaskQuoteRequest(base).key, taggedMaskQuoteRequest(edited).key);
  assert.notEqual(taggedMaskQuoteRequest(base).key, taggedMaskQuoteRequest({ ...base, batchCount: 3 }).key);
});
