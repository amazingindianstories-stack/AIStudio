import assert from "node:assert/strict";
import test from "node:test";
import { useStore } from "./store";

const MASK = { baseImage: "/api/media/uploads/base.png", mask: "data:image/png;base64,AAAA" };

function withStore(patch, run) {
  const previous = useStore.getState();
  useStore.setState({ availableModelIds: null, imageMask: null, maskEditorTarget: null, ...patch });
  try {
    run();
  } finally {
    useStore.setState(previous, true);
  }
}

test("applying a mask with Nano Banana 3 selected keeps NB3 and the mask", () => {
  withStore({}, () => {
    useStore.getState().setMode("image");
    useStore.getState().setModel("Nano Banana 3");
    useStore.getState().applyImageMask(MASK);
    const s = useStore.getState();
    assert.equal(s.mode, "image");
    assert.equal(s.model, "Nano Banana 3");
    assert.deepEqual(s.imageMask, MASK);
  });
});

test("applying a mask from another model or mode switches to a mask-capable image model", () => {
  for (const mode of ["image", "video"]) {
    withStore({}, () => {
      useStore.getState().setMode(mode);
      assert.notEqual(useStore.getState().model, "Nano Banana 3");
      useStore.getState().applyImageMask(MASK);
      const s = useStore.getState();
      assert.equal(s.mode, "image");
      assert.equal(s.model, "Nano Banana 3");
      assert.deepEqual(s.imageMask, MASK);
    });
  }
});
