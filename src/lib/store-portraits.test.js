import assert from "node:assert/strict";
import test from "node:test";
import { useStore } from "./store";

const p = (id, createdAt, extra = {}) => ({ id, name: `Face ${id}`, imageUrl: `/api/media/uploads/portrait/${id}`, state: "ready", origin: "upload", createdAt, ...extra });
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

async function withStore(run) {
  const previous = useStore.getState();
  const fetchBefore = globalThis.fetch;
  const calls = [];
  try {
    useStore.setState({ portraitGalleryOpen: false, portraits: { enabled: null, items: [], next: null, loading: false, loadingMore: false, error: null, query: "" }, portraitUploads: [], referencePortraits: {} });
    await run((handler) => { globalThis.fetch = async (url, init = {}) => { calls.push({ url: String(url), init }); return handler(String(url), init); }; }, calls);
  } finally {
    globalThis.fetch = fetchBefore;
    useStore.setState(previous, true);
  }
}

test("loadPortraits pages with the keyset cursor and passes the search", async () => {
  await withStore(async (stub, calls) => {
    stub((url) => (url.includes("cursor=c1")
      ? json({ enabled: true, portraits: [p("c", 1)], next: null })
      : json({ enabled: true, portraits: [p("a", 3), p("b", 2)], next: "c1" })));
    await useStore.getState().loadPortraits({ query: "face" });
    assert.match(calls[0].url, /^\/api\/portraits\?limit=100&q=face$/);
    let state = useStore.getState().portraits;
    assert.deepEqual(state.items.map((i) => i.id), ["a", "b"]);
    assert.equal(state.next, "c1");
    await useStore.getState().loadPortraits({ more: true });
    assert.match(calls[1].url, /cursor=c1/);
    state = useStore.getState().portraits;
    assert.deepEqual(state.items.map((i) => i.id), ["a", "b", "c"]);
    assert.equal(state.next, null);
    assert.equal(state.enabled, true);
  });
});

test("a disabled backend leaves an empty, unavailable gallery", async () => {
  await withStore(async (stub) => {
    stub(() => json({ enabled: false, portraits: [], next: null }));
    await useStore.getState().loadPortraits();
    const state = useStore.getState().portraits;
    assert.equal(state.enabled, false);
    assert.deepEqual(state.items, []);
  });
});

test("a failed load keeps the gallery undecided and reports the error", async () => {
  await withStore(async (stub) => {
    stub(() => json({ error: "boom" }, 500));
    await useStore.getState().loadPortraits();
    const state = useStore.getState().portraits;
    assert.equal(state.enabled, null);
    assert.ok(state.error);
    assert.equal(state.loading, false);
  });
});

test("deletePortraits removes at once with one request and puts refused ones back", async () => {
  await withStore(async (stub, calls) => {
    useStore.setState({ portraits: { ...useStore.getState().portraits, enabled: true, items: [p("c", 3), p("b", 2), p("a", 1)] } });
    let during = null;
    stub(() => {
      during = useStore.getState().portraits.items.map((i) => i.id);
      return json({ results: [{ id: "c", ok: true }, { id: "b", ok: false, error: "BUSY", message: "In use right now." }, { id: "a", ok: false, error: "NOT_FOUND" }] });
    });
    const result = await useStore.getState().deletePortraits(["c", "b", "a", "c"]);
    assert.deepEqual(during, [], "optimistic: all three were already gone while the request was in flight");
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "/api/portraits/delete");
    assert.deepEqual(JSON.parse(calls[0].init.body), { ids: ["c", "b", "a"] });
    assert.equal(result.ok, false);
    assert.equal(result.removed, 2, "NOT_FOUND counts as gone (someone else deleted it)");
    assert.deepEqual(result.failed, [{ id: "b", error: "In use right now." }]);
    assert.deepEqual(useStore.getState().portraits.items.map((i) => i.id), ["b"]);
  });
});

test("a refresh requested before a delete landed cannot bring the deleted card back, even if it resolves after", async () => {
  await withStore(async (stub) => {
    useStore.setState({ portraits: { ...useStore.getState().portraits, enabled: true, items: [p("b", 2), p("a", 1)] } });
    let releaseList;
    const held = new Promise((resolve) => { releaseList = resolve; });
    let lists = 0;
    stub(async (url) => {
      if (url === "/api/portraits/delete") return json({ results: [{ id: "a", ok: true }] });
      lists += 1;
      if (lists === 1) await held;
      return json({ enabled: true, portraits: [p("b", 2), p("a", 1)], next: null });
    });
    const stale = useStore.getState().loadPortraits({ refresh: true });
    const result = await useStore.getState().deletePortraits(["a"]);
    assert.equal(result.ok, true);
    releaseList();
    await stale;
    assert.deepEqual(useStore.getState().portraits.items.map((i) => i.id), ["b"], "the stale page must not re-add a");
    await useStore.getState().loadPortraits({ refresh: true });
    assert.deepEqual(useStore.getState().portraits.items.map((i) => i.id), ["b", "a"], "a request made after the delete is trusted again");
  });
});

test("deletePortraits restores everything when the request itself fails", async () => {
  await withStore(async (stub) => {
    useStore.setState({ portraits: { ...useStore.getState().portraits, enabled: true, items: [p("b", 2), p("a", 1)] } });
    stub(() => { throw new Error("offline"); });
    const result = await useStore.getState().deletePortraits(["a", "b"]);
    assert.equal(result.removed, 0);
    assert.equal(result.failed.length, 2);
    assert.deepEqual(useStore.getState().portraits.items.map((i) => i.id), ["b", "a"]);
  });
});

test("renamePortrait updates the card from the server's answer", async () => {
  await withStore(async (stub, calls) => {
    useStore.setState({ portraits: { ...useStore.getState().portraits, enabled: true, items: [p("a", 1)] } });
    stub(() => json({ portrait: p("a", 1, { name: "Sati" }) }));
    const result = await useStore.getState().renamePortrait("a", "  Sati ");
    assert.equal(result.ok, true);
    assert.equal(calls[0].init.method, "PATCH");
    assert.deepEqual(JSON.parse(calls[0].init.body), { name: "Sati" });
    assert.equal(useStore.getState().portraits.items[0].name, "Sati");
    assert.equal((await useStore.getState().renamePortrait("a", "   ")).ok, false);
  });
});

test("uploadPortraits refuses oversized and non-image files per item without any request", async () => {
  await withStore(async (stub, calls) => {
    stub(() => json({}));
    const big = { name: "big.png", type: "image/png", size: 31 * 1024 * 1024 };
    const clip = { name: "clip.mp4", type: "video/mp4", size: 100 };
    const result = await useStore.getState().uploadPortraits([big, clip]);
    assert.deepEqual(result, { added: 0, failed: 2 });
    assert.equal(calls.length, 0);
    const tiles = useStore.getState().portraitUploads;
    assert.equal(tiles.length, 2);
    assert.ok(tiles.every((t) => t.state === "error"));
    assert.match(tiles.find((t) => t.name === "big").error, /larger than 30 MB/);
    useStore.getState().dismissPortraitUpload(tiles[0].key);
    assert.equal(useStore.getState().portraitUploads.length, 1);
  });
});

test("attachPortraitsToComposer adds labelled portrait references once, closes the gallery once and dedupes within one add", async () => {
  await withStore(async () => {
    useStore.setState({ portraitGalleryOpen: true, referenceImages: [], referenceKinds: [], referenceLabels: [], referenceTags: [], referenceIds: [], referenceVideos: [], referenceAudios: [] });
    const a = p("a", 1, { name: "Sati" }), b = p("b", 2, { name: "Zain" });
    let closes = 0;
    const unsubscribe = useStore.subscribe((state, before) => { if (before.portraitGalleryOpen && !state.portraitGalleryOpen) closes += 1; });
    const result = useStore.getState().attachPortraitsToComposer([a, b, a]);
    unsubscribe();
    assert.deepEqual(result, { ok: true, count: 2 });
    const state = useStore.getState();
    assert.deepEqual(state.referenceImages, [a.imageUrl, b.imageUrl]);
    assert.deepEqual(state.referenceKinds, ["portrait", "portrait"]);
    assert.deepEqual(state.referenceLabels, ["Sati", "Zain"]);
    assert.equal(state.portraitGalleryOpen, false);
    assert.equal(closes, 1);
    useStore.setState({ portraitGalleryOpen: true });
    assert.deepEqual(useStore.getState().attachPortraitsToComposer([a]), { ok: true, count: 1 });
    const again = useStore.getState();
    assert.equal(again.referenceImages.length, 3, "the same portrait can be added again");
    assert.equal(new Set(again.referenceIds).size, 3, "each occurrence has its own reference id");
  });
});

test("attachPortraitsToComposer refuses unusable portraits and more than 50 references", async () => {
  await withStore(async () => {
    useStore.setState({ portraitGalleryOpen: true, referenceImages: Array(49).fill("/x"), referenceKinds: Array(49).fill("image"), referenceLabels: [], referenceTags: [], referenceIds: [], referenceVideos: [], referenceAudios: [] });
    assert.equal(useStore.getState().attachPortraitsToComposer([p("a", 1, { state: "unusable" })]).ok, false);
    const over = useStore.getState().attachPortraitsToComposer([p("a", 1), p("b", 2)]);
    assert.equal(over.ok, false);
    assert.match(over.error, /at most 50/);
    assert.equal(useStore.getState().portraitGalleryOpen, true);
    assert.equal(useStore.getState().referenceImages.length, 49);
  });
});

test("the status poll runs only while something is preparing, backs off, pauses when hidden and stops when closed", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const documentBefore = globalThis.document;
  try {
    await withStore(async (stub, calls) => {
      let items = [p("a", 2, { state: "preparing" }), p("b", 1)];
      stub(() => json({ enabled: true, portraits: items, next: null }));
      useStore.setState({ portraitGalleryOpen: true });
      await useStore.getState().loadPortraits({ query: "" });
      assert.equal(calls.length, 1);
      t.mock.timers.tick(2999);
      assert.equal(calls.length, 1, "first poll is 3 seconds after the load");
      t.mock.timers.tick(1);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(calls.length, 2);
      assert.match(calls[1].url, /limit=100/);
      t.mock.timers.tick(3000);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(calls.length, 2, "nothing changed, so the next poll waits longer than 3 seconds");
      t.mock.timers.tick(1500);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(calls.length, 3);
      globalThis.document = { hidden: true };
      t.mock.timers.tick(60000);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(calls.length, 3, "a hidden tab makes no requests");
      globalThis.document = { hidden: false };
      items = [p("a", 2, { state: "ready" }), p("b", 1)];
      t.mock.timers.tick(15000);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(calls.length, 4, "polling resumes when the tab is visible again");
      assert.equal(useStore.getState().portraits.items[0].state, "ready");
      t.mock.timers.tick(60000);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(calls.length, 4, "nothing is preparing any more, so polling has stopped");
      items = [p("a", 2, { state: "waiting" }), p("b", 1)];
      await useStore.getState().loadPortraits({ refresh: true });
      useStore.setState({ portraitGalleryOpen: false });
      t.mock.timers.tick(60000);
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(calls.length, 5, "closing the gallery stops the poll");
    });
  } finally {
    globalThis.document = documentBefore;
  }
});

test("attachPortraitsToComposer sends a video portrait to the reference clips and refuses it on a model without clip references", async () => {
  await withStore(async () => {
    const clip = p("c", 3, { name: "Walk", kind: "video", imageUrl: null, videoUrl: "/api/media/uploads/portrait/c", posterUrl: "/api/media/thumbs/poster/uploads/portrait/c.webp" });
    useStore.setState({ model: "Seedance 2.0", portraitGalleryOpen: true, referenceImages: [], referenceKinds: [], referenceLabels: [], referenceTags: [], referenceIds: [], referenceVideos: [], videoNotes: [], referenceAudios: [] });
    assert.deepEqual(useStore.getState().attachPortraitsToComposer([clip]), { ok: true, count: 1 });
    const state = useStore.getState();
    assert.deepEqual(state.referenceVideos, [clip.videoUrl]);
    assert.equal(state.videoNotes[0].name, "Walk");
    assert.deepEqual(state.referenceImages, []);
    assert.equal(state.portraitGalleryOpen, false);
    useStore.setState({ model: "Nano Banana 2", portraitGalleryOpen: true, referenceVideos: [], videoNotes: [] });
    const refused = useStore.getState().attachPortraitsToComposer([clip]);
    assert.equal(refused.ok, false);
    assert.match(refused.error, /Seedance/);
    assert.ok(!refused.error.includes("—"));
    assert.deepEqual(useStore.getState().referenceVideos, []);
  });
});

test("attachPortraitsToComposer keeps clip portraits within the model's reference clip room and attaches a clip once", async () => {
  await withStore(async () => {
    const clip = (id) => p(id, 1, { kind: "video", imageUrl: null, videoUrl: `/api/media/uploads/portrait/${id}`, posterUrl: null });
    const empty = { referenceImages: [], referenceKinds: [], referenceLabels: [], referenceTags: [], referenceIds: [], referenceVideos: [], videoNotes: [], referenceAudios: [] };
    useStore.setState({ ...empty, model: "Seedance 2.0", portraitGalleryOpen: true });
    const four = ["a", "b", "c", "d"].map(clip);
    const refused = useStore.getState().attachPortraitsToComposer(four);
    assert.equal(refused.ok, false);
    assert.match(refused.error, /room for 3 more reference clips/);
    assert.deepEqual(useStore.getState().referenceVideos, []);
    assert.equal(useStore.getState().portraitGalleryOpen, true);

    assert.deepEqual(useStore.getState().attachPortraitsToComposer(four.slice(0, 2)), { ok: true, count: 2 });
    assert.deepEqual(useStore.getState().attachPortraitsToComposer(four.slice(0, 3)), { ok: true, count: 1 }, "an attached clip does not use room again");
    assert.deepEqual(useStore.getState().referenceVideos, four.slice(0, 3).map((c) => c.videoUrl));
    assert.match(useStore.getState().attachPortraitsToComposer([four[3]]).error, /room for 0 more reference clips/);

    useStore.setState({ ...empty, model: "Seedance 2.5" });
    assert.deepEqual(useStore.getState().attachPortraitsToComposer(four), { ok: true, count: 4 });
  });
});

test("reference answers are keyed by reference, and an older answer never overwrites a newer one", async () => {
  await withStore(async (stub, calls) => {
    const a = "/api/media/uploads/image-reference/a";
    const b = "/api/media/uploads/image-reference/b";
    let releaseFirst;
    const first = new Promise((resolve) => { releaseFirst = resolve; });
    stub(async () => {
      if (calls.length === 1) {
        await first;
        return json({ references: [{ reference: a, state: "unknown" }, { reference: b, state: "unknown" }] });
      }
      return json({ references: [{ reference: a, state: "portrait", portrait: { id: "p", state: "ready" } }] });
    });
    const older = useStore.getState().loadReferencePortraits([a, b, "asset://x"]);
    await useStore.getState().loadReferencePortraits([a]);
    releaseFirst();
    await older;
    assert.equal(calls[0].url, `/api/portraits/references?ref=${encodeURIComponent(a)}&ref=${encodeURIComponent(b)}`);
    assert.equal(calls[0].init.cache, "no-store");
    const answers = useStore.getState().referencePortraits;
    assert.equal(answers[a].state, "portrait", "the later answer for a stands");
    assert.equal(answers[b].state, "unknown", "b was only asked by the older request, so its answer applies");
  });
});

test("no lookup while portraits are off, and a 404 or failure keeps what is known", async () => {
  await withStore(async (stub, calls) => {
    const a = "/api/media/uploads/image-reference/a";
    useStore.setState({ referencePortraits: { [a]: { reference: a, state: "face" } } });
    stub(() => json({ error: "PORTRAITS_DISABLED" }, 404));
    await useStore.getState().loadReferencePortraits(["asset://only"]);
    assert.equal(calls.length, 0, "nothing the server can judge");
    await useStore.getState().loadReferencePortraits([a]);
    stub(() => json({ error: "boom" }, 500));
    await useStore.getState().loadReferencePortraits([a]);
    assert.equal(useStore.getState().referencePortraits[a].state, "face");
    useStore.setState({ portraits: { ...useStore.getState().portraits, enabled: false } });
    await useStore.getState().loadReferencePortraits([a]);
    assert.equal(calls.length, 2, "a disabled gallery is not asked");
  });
});

test("trying a refused face again stores the new answer, and a failure says why", async () => {
  await withStore(async (stub, calls) => {
    const a = "/api/media/uploads/image-reference/a";
    useStore.setState({ referencePortraits: { [a]: { reference: a, state: "refused", retry: true } } });
    stub(() => json({ reference: { reference: a, state: "face", retry: false } }));
    assert.deepEqual(await useStore.getState().retryReferencePortrait(a), { ok: true });
    assert.equal(calls[0].url, "/api/portraits/references/retry");
    assert.equal(calls[0].init.method, "POST");
    assert.deepEqual(JSON.parse(calls[0].init.body), { reference: a });
    assert.equal(useStore.getState().referencePortraits[a].state, "face");
    stub(() => json({ error: "NOT_FOUND", message: "That reference is not stored here." }, 404));
    const failed = await useStore.getState().retryReferencePortrait(a);
    assert.equal(failed.ok, false);
    assert.ok(failed.error);
    assert.equal(useStore.getState().referencePortraits[a].state, "face");
  });
});
