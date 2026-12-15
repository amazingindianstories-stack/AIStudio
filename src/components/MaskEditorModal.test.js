import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';

// React DOM probes browser event support when it loads, so the DOM must exist before it is imported.
const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost', pretendToBeVisual: true });
class FakeImage {
  set src(value) {
    this.naturalWidth = SIZE; this.naturalHeight = SIZE; this._src = value;
    this.fill = FakeImage.fills[value];
    setTimeout(() => this.onload?.(), 0);
  }
}
FakeImage.fills = {};
Object.assign(globalThis, { window: dom.window, document: dom.window.document, HTMLElement: dom.window.HTMLElement,
  IS_REACT_ACT_ENVIRONMENT: true, Image: FakeImage, MouseEvent: dom.window.MouseEvent, Event: dom.window.Event });
const React = require('react');
const { act } = React;
globalThis.React = React;
const { createRoot } = require('react-dom/client');
const { useStore } = require('@/lib/store');
const { MaskEditorModal } = require('./MaskEditorModal.jsx');

const SIZE = 512;

/** A tiny in-memory 2D canvas: enough of the API for the editor's fills, strokes, pixel reads and PNG export. */
function installFakeCanvas(window) {
  const proto = window.HTMLCanvasElement.prototype;
  const store = new WeakMap();
  const ops = new WeakMap();
  window.canvasOps = (canvas) => ops.get(canvas) || [];
  const log = (canvas, op) => { if (!ops.has(canvas)) ops.set(canvas, []); ops.get(canvas).push(op); };
  const pixels = (canvas) => {
    if (!store.has(canvas)) store.set(canvas, new Uint8ClampedArray(Math.max(1, canvas.width) * Math.max(1, canvas.height) * 4));
    return store.get(canvas);
  };
  proto.getContext = function () {
    const canvas = this;
    const state = { fillStyle: '#000000', strokeStyle: '#ffffff', lineWidth: 1, path: [] };
    const paint = (x0, y0, x1, y1, value) => {
      const data = pixels(canvas);
      for (let y = Math.max(0, Math.floor(y0)); y < Math.min(canvas.height, Math.ceil(y1)); y += 1)
        for (let x = Math.max(0, Math.floor(x0)); x < Math.min(canvas.width, Math.ceil(x1)); x += 1)
          data.set([value, value, value, 255], (y * canvas.width + x) * 4);
    };
    return Object.assign(state, {
      fillRect: (x, y, w, h) => paint(x, y, x + w, y + h, state.fillStyle === '#ffffff' ? 255 : 0),
      beginPath: () => { state.path = []; },
      moveTo: (x, y) => state.path.push([x, y]),
      lineTo: (x, y) => state.path.push([x, y]),
      stroke: () => {
        const half = state.lineWidth / 2;
        for (const [x, y] of state.path) paint(x - half, y - half, x + half, y + half, state.strokeStyle === '#ffffff' ? 255 : 0);
      },
      getImageData: () => ({ data: new Uint8ClampedArray(pixels(canvas)) }),
      putImageData: (image) => pixels(canvas).set(image.data),
      clearRect: (x, y, w, h) => { log(canvas, `clear ${x},${y},${w},${h}`); paint(x, y, x + w, y + h, 0); },
      // An image with a registered fill colour paints that RGBA over the whole canvas, like an uploaded mask PNG.
      drawImage: (source) => {
        log(canvas, 'draw');
        if (!source.fill) return;
        const data = pixels(canvas);
        for (let i = 0; i < data.length; i += 4) data.set(source.fill, i);
      },
    });
  };
  // The exported "PNG" names its painted bounding box so tests can tell which layer a stroke landed on.
  proto.toDataURL = function () {
    const data = pixels(this);
    let minX = Infinity;
    let maxX = -1;
    for (let i = 0; i < data.length; i += 4) {
      if (data[i] === 255) {
        const x = (i / 4) % this.width;
        minX = Math.min(minX, x);
        maxX = Math.max(maxX, x);
      }
    }
    return `data:image/png;base64,${Buffer.from(JSON.stringify({ minX, maxX })).toString('base64')}`;
  };
  proto.getBoundingClientRect = () => ({ left: 0, top: 0, width: SIZE, height: SIZE, right: SIZE, bottom: SIZE });
}

async function withEditor(run) {
  document.body.innerHTML = '<div id="root"></div>';
  installFakeCanvas(dom.window);
  const previous = useStore.getState();
  useStore.setState({ imageMask: null, maskEditorTarget: null });
  const root = createRoot(document.querySelector('#root'));
  const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)); });
  const ui = {
    settle,
    $: (selector) => document.querySelector(selector),
    button: (name) => [...document.querySelectorAll('button')].find((b) => b.textContent.trim() === name),
    regionTabs: () => [...document.querySelectorAll('[aria-label="Mask regions"] button[aria-pressed]')],
    async click(element) { await act(async () => { element.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); }); },
    async type(selector, value) {
      const input = document.querySelector(selector);
      await act(async () => {
        Object.getOwnPropertyDescriptor(dom.window.HTMLInputElement.prototype, 'value').set.call(input, value);
        input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
      });
    },
    async stroke(x, y) {
      const canvas = document.querySelector('canvas');
      const fire = (type) => act(async () => { canvas.dispatchEvent(new dom.window.MouseEvent(type, { bubbles: true, clientX: x, clientY: y })); });
      await fire('pointerdown');
      await fire('pointerup');
    },
    async open(target = { url: '/api/media/base.png' }) {
      await act(async () => { useStore.setState({ maskEditorTarget: target }); });
      for (let i = 0; i < 100 && !ui.regionTabs().length; i += 1) await settle();
    },
  };
  try {
    await act(async () => root.render(React.createElement(MaskEditorModal)));
    await run(ui);
  } finally {
    await act(async () => root.unmount());
    useStore.setState(previous, true);
  }
}

const decode = (url) => JSON.parse(Buffer.from(url.split(',')[1], 'base64').toString());

test('one untagged region keeps the single-mask contract', async () => {
  await withEditor(async (ui) => {
    await ui.open();
    assert.equal(ui.regionTabs().length, 1);
    assert.ok(ui.button('Apply mask').disabled, 'nothing painted yet');
    await ui.stroke(100, 100);
    await ui.click(ui.button('Apply mask'));
    const mask = useStore.getState().imageMask;
    assert.deepEqual(Object.keys(mask).sort(), ['baseImage', 'mask']);
    assert.equal(mask.baseImage, '/api/media/base.png');
    assert.equal(useStore.getState().maskEditorTarget, null);
  });
});

test('several layers each get a colour, a tag and an instruction, and strokes land on the selected layer only', async () => {
  await withEditor(async (ui) => {
    await ui.open();
    await ui.stroke(100, 100);
    await ui.type('[aria-label="Region tag"]', 'Shirt');
    await ui.type('[aria-label="Region instruction"]', 'Change to blue linen');
    await ui.click(ui.button('Add region'));
    assert.equal(ui.regionTabs().length, 2);
    assert.equal(ui.regionTabs()[1].getAttribute('aria-pressed'), 'true', 'the new layer is selected');
    assert.equal(ui.$('[aria-label="Region tag"]').value, '', 'a new layer starts empty');
    const colours = ui.regionTabs().map((tab) => tab.querySelector('span').style.background);
    assert.equal(new Set(colours).size, 2, 'distinct layer colours');
    await ui.stroke(400, 400);
    await ui.type('[aria-label="Region tag"]', 'Hat');
    await ui.type('[aria-label="Region instruction"]', 'Make it red');
    assert.deepEqual(ui.regionTabs().map((tab) => tab.textContent.trim()), ['Shirt', 'Hat']);
    await ui.click(ui.regionTabs()[0]);
    assert.equal(ui.$('[aria-label="Region tag"]').value, 'Shirt');
    assert.equal(ui.$('[aria-label="Region instruction"]').value, 'Change to blue linen');
    await ui.click(ui.button('Apply mask'));
    const { regions, baseImage, mask } = useStore.getState().imageMask;
    assert.equal(mask, undefined);
    assert.equal(baseImage, '/api/media/base.png');
    assert.deepEqual(regions.map(({ tag, instruction }) => ({ tag, instruction })),
      [{ tag: 'Shirt', instruction: 'Change to blue linen' }, { tag: 'Hat', instruction: 'Make it red' }]);
    const [first, second] = regions.map((region) => decode(region.mask));
    assert.ok(first.maxX < 200 && second.minX > 300, 'each stroke is only in its own layer');
  });
});

test('eraser acts on the selected layer, and an emptied layer blocks Apply', async () => {
  await withEditor(async (ui) => {
    await ui.open();
    await ui.stroke(100, 100);
    await ui.click(ui.button('Add region'));
    await ui.type('[aria-label="Region tag"]', 'B');
    await ui.type('[aria-label="Region instruction"]', 'Do B');
    await ui.stroke(400, 400);
    await ui.click(ui.button('Eraser'));
    await ui.stroke(400, 400);
    await ui.click(ui.regionTabs()[0]);
    await ui.type('[aria-label="Region tag"]', 'A');
    await ui.type('[aria-label="Region instruction"]', 'Do A');
    await ui.click(ui.button('Apply mask'));
    assert.match(ui.$('[role="alert"]').textContent, /Paint an area in every region/);
    assert.equal(useStore.getState().imageMask, null);
    // Region A (never erased) still keeps its stroke.
    await ui.click(ui.regionTabs()[1]);
    await ui.click(ui.button('Delete region'));
    assert.equal(ui.regionTabs().length, 1);
    assert.equal(ui.$('[role="alert"]'), null, 'deleting the empty region clears its stale error');
    await ui.click(ui.button('Apply mask'));
    const { regions } = useStore.getState().imageMask;
    assert.equal(regions.length, 1);
    assert.equal(regions[0].tag, 'A');
  });
});

test('tags and instructions are required once any region is tagged, and tags are unique', async () => {
  await withEditor(async (ui) => {
    await ui.open();
    await ui.stroke(100, 100);
    await ui.type('[aria-label="Region tag"]', 'Shirt');
    await ui.click(ui.button('Apply mask'));
    assert.match(ui.$('[role="alert"]').textContent, /tag and an instruction/);
    await ui.type('[aria-label="Region instruction"]', 'Blue');
    await ui.click(ui.button('Add region'));
    await ui.stroke(400, 400);
    await ui.type('[aria-label="Region tag"]', 'SHIRT');
    await ui.type('[aria-label="Region instruction"]', 'Red');
    await ui.click(ui.button('Apply mask'));
    assert.match(ui.$('[role="alert"]').textContent, /unique tag/);
    assert.equal(useStore.getState().imageMask, null);
  });
});

test('the editor allows at most four regions and the last region cannot be deleted', async () => {
  await withEditor(async (ui) => {
    await ui.open();
    assert.ok(ui.button('Delete region').disabled);
    for (let i = 0; i < 3; i += 1) await ui.click(ui.button('Add region'));
    assert.equal(ui.regionTabs().length, 4);
    assert.ok(ui.button('Add region').disabled);
  });
});

test('reopening a tagged edit restores every region with its tag and instruction', async () => {
  await withEditor(async (ui) => {
    const mask = `data:image/png;base64,${Buffer.from('{}').toString('base64')}`;
    await ui.open({ url: '/api/media/base.png', existingRegions: [
      { tag: 'Shirt', instruction: 'Blue', mask }, { tag: 'Hat', instruction: 'Red', mask }] });
    assert.deepEqual(ui.regionTabs().map((tab) => tab.textContent.trim()), ['Shirt', 'Hat']);
    await ui.click(ui.regionTabs()[1]);
    assert.equal(ui.$('[aria-label="Region instruction"]').value, 'Red');
  });
});

test('every repaint clears the display first so erased strokes over transparent pixels do not stay tinted', async () => {
  await withEditor(async (ui) => {
    await ui.open();
    const display = ui.$('canvas');
    await ui.stroke(100, 100);
    await ui.click(ui.button('Eraser'));
    await ui.stroke(100, 100);
    const repaints = dom.window.canvasOps(display).join('|').split(`clear 0,0,${SIZE},${SIZE}`).slice(1);
    assert.ok(repaints.length >= 3, 'load, paint and erase each repaint from a cleared canvas');
    for (const repaint of repaints) assert.equal(repaint.split('|').filter(Boolean)[0], 'draw', 'the base image is drawn right after clearing');
  });
});

test('an uploaded mask PNG is binarized by luminance, not by its red channel', async () => {
  const { createObjectURL, revokeObjectURL } = URL;
  let next = 0;
  URL.createObjectURL = () => `blob:mask-${next++}`;
  URL.revokeObjectURL = () => {};
  const upload = async (ui, rgba) => {
    FakeImage.fills[`blob:mask-${next}`] = rgba;
    const input = ui.$('input[type="file"]');
    Object.defineProperty(input, 'files', { configurable: true, value: [new dom.window.File(['x'], 'mask.png', { type: 'image/png' })] });
    await act(async () => { input.dispatchEvent(new dom.window.Event('change', { bubbles: true })); });
    await ui.settle();
  };
  try {
    await withEditor(async (ui) => {
      await ui.open();
      await upload(ui, [255, 0, 0, 255]);
      await ui.click(ui.button('Apply mask'));
      assert.match(ui.$('[role="alert"]').textContent, /Paint an area in every region/, 'pure red is dark, so nothing is editable');
      assert.equal(useStore.getState().imageMask, null);
      await upload(ui, [0, 255, 255, 255]);
      await ui.click(ui.button('Apply mask'));
      const { mask } = useStore.getState().imageMask;
      assert.deepEqual(decode(mask), { minX: 0, maxX: SIZE - 1 }, 'bright cyan is fully editable');
    });
  } finally {
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    FakeImage.fills = {};
  }
});
