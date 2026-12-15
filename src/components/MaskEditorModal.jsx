"use client";

import { useEffect, useRef, useState } from "react";
import { Eraser, Paintbrush, RotateCcw, Upload, X } from "lucide-react";
import { useStore } from "@/lib/store";
import { cn } from "@/lib/utils";

const COLORS = ['#ef4444', '#38bdf8', '#a78bfa', '#fbbf24'];
const TINT_ALPHA = 145 / 255;

function rebuildTint(layer) {
  const { canvas, tint } = layer;
  const pixels = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height);
  const data = pixels.data;
  const [r, g, b] = layer.color.match(/\w\w/g).map((value) => parseInt(value, 16));
  for (let i = 0; i < data.length; i += 4) {
    data[i + 3] = data[i] > 127 ? 255 : 0;
    data[i] = r;
    data[i + 1] = g;
    data[i + 2] = b;
  }
  tint.getContext('2d').putImageData(pixels, 0, 0);
}

function binaryMask(canvas) {
  const result = document.createElement('canvas');
  result.width = canvas.width;
  result.height = canvas.height;
  const ctx = result.getContext('2d');
  const pixels = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height);
  let painted = false;
  for (let i = 0; i < pixels.data.length; i += 4) {
    const value = pixels.data[i] > 127 ? 255 : 0;
    painted ||= value === 255;
    pixels.data[i] = pixels.data[i + 1] = pixels.data[i + 2] = value;
    pixels.data[i + 3] = 255;
  }
  ctx.putImageData(pixels, 0, 0);
  return { url: result.toDataURL('image/png'), painted };
}

/** Independent binary layers are submitted as sequential native NB3 edits. */
export function MaskEditorModal() {
  const target = useStore((s) => s.maskEditorTarget);
  const closeMaskEditor = useStore((s) => s.closeMaskEditor);
  const applyImageMask = useStore((s) => s.applyImageMask);
  const displayCanvasRef = useRef(null);
  const baseImageRef = useRef(null);
  const layersRef = useRef([]);
  const fileInputRef = useRef(null);
  const drawingRef = useRef(false);
  const lastPointRef = useRef(null);
  const [layers, setLayers] = useState([]);
  const [selected, setSelected] = useState(0);
  const [tool, setTool] = useState('brush');
  const [brushSize, setBrushSize] = useState(40);
  const [hasStrokes, setHasStrokes] = useState(false);
  const [dimensions, setDimensions] = useState(null);
  const [loadError, setLoadError] = useState('');
  const [formError, setFormError] = useState('');

  const syncLayers = () => setLayers(layersRef.current.map(({ tag, instruction, color }) => ({ tag, instruction, color })));
  const renderComposite = () => {
    const display = displayCanvasRef.current;
    if (!display || !baseImageRef.current) return;
    const ctx = display.getContext('2d');
    ctx.clearRect(0, 0, display.width, display.height);
    ctx.globalAlpha = 1;
    ctx.drawImage(baseImageRef.current, 0, 0, display.width, display.height);
    ctx.globalAlpha = TINT_ALPHA;
    for (const layer of layersRef.current) ctx.drawImage(layer.tint, 0, 0);
    ctx.globalAlpha = 1;
  };

  const makeLayer = (width, height, color, values = {}) => {
    const [canvas, tint] = [0, 1].map(() => {
      const element = document.createElement('canvas');
      element.width = width;
      element.height = height;
      return element;
    });
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#000000';
    ctx.fillRect(0, 0, width, height);
    return { tag: '', instruction: '', ...values, color, canvas, tint };
  };

  useEffect(() => {
    if (!target?.url) return;
    let cancelled = false;
    setLoadError('');
    setFormError('');
    setHasStrokes(false);
    setDimensions(null);
    setSelected(0);
    layersRef.current = [];
    setLayers([]);
    const load = (url) => new Promise((resolve, reject) => {
      const img = new Image();
      img.crossOrigin = 'anonymous';
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error('Could not load image for mask editing.'));
      img.src = url;
    });
    (async () => {
      try {
        const img = await load(target.url);
        const entries = target.existingRegions || [{ mask: target.existingMask }];
        const loaded = await Promise.all(entries.map(async (entry, i) => {
          const layer = makeLayer(img.naturalWidth, img.naturalHeight, COLORS[i], entry);
          if (entry.mask) {
            layer.canvas.getContext('2d').drawImage(await load(entry.mask), 0, 0, img.naturalWidth, img.naturalHeight);
            rebuildTint(layer);
          }
          return layer;
        }));
        if (cancelled) return;
        baseImageRef.current = img;
        layersRef.current = loaded;
        syncLayers();
        setDimensions({ width: img.naturalWidth, height: img.naturalHeight });
        displayCanvasRef.current.width = img.naturalWidth;
        displayCanvasRef.current.height = img.naturalHeight;
        setHasStrokes(loaded.some((layer) => binaryMask(layer.canvas).painted));
        renderComposite();
      } catch (error) {
        if (!cancelled) setLoadError(error.message);
      }
    })();
    return () => { cancelled = true; };
  }, [target]);

  if (!target) return null;
  const selectedLayer = layers[selected];
  const canvasPoint = (e) => {
    const canvas = displayCanvasRef.current;
    const rect = canvas?.getBoundingClientRect();
    if (!dimensions || !rect?.width || !rect.height) return null;
    return { x: (e.clientX - rect.left) / rect.width * canvas.width, y: (e.clientY - rect.top) / rect.height * canvas.height };
  };
  const paintSegment = (from, to) => {
    const layer = layersRef.current[selected];
    if (!layer) return;
    const width = brushSize * Math.max(0.5, Math.max(layer.canvas.width, layer.canvas.height) / 1024);
    const stroke = (ctx, color, operation) => {
      ctx.globalCompositeOperation = operation;
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      ctx.lineCap = ctx.lineJoin = 'round';
      ctx.beginPath();
      ctx.moveTo(from.x, from.y);
      ctx.lineTo(to.x, to.y);
      ctx.stroke();
      ctx.globalCompositeOperation = 'source-over';
    };
    const brush = tool === 'brush';
    stroke(layer.canvas.getContext('2d'), brush ? '#ffffff' : '#000000', 'source-over');
    stroke(layer.tint.getContext('2d'), layer.color, brush ? 'source-over' : 'destination-out');
    setHasStrokes(true);
    setFormError('');
    renderComposite();
  };
  const handlePointerDown = (e) => {
    const point = canvasPoint(e);
    if (!point) return;
    e.currentTarget.setPointerCapture?.(e.pointerId);
    drawingRef.current = true;
    lastPointRef.current = point;
    paintSegment(point, point);
  };
  const handlePointerMove = (e) => {
    if (!drawingRef.current) return;
    const point = canvasPoint(e);
    if (!point) return;
    paintSegment(lastPointRef.current || point, point);
    lastPointRef.current = point;
  };
  const handlePointerUp = () => { drawingRef.current = false; lastPointRef.current = null; };
  const clearMask = () => {
    const layer = layersRef.current[selected];
    if (!layer) return;
    const { canvas, tint } = layer;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#000000';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    tint.getContext('2d').clearRect(0, 0, tint.width, tint.height);
    renderComposite();
  };
  const updateLayer = (key, value) => {
    layersRef.current[selected][key] = value;
    setFormError('');
    syncLayers();
  };
  const handleUploadMask = async (file) => {
    const layer = layersRef.current[selected];
    if (!file || !layer) return;
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const ctx = layer.canvas.getContext('2d');
      ctx.fillStyle = '#000000';
      ctx.fillRect(0, 0, layer.canvas.width, layer.canvas.height);
      ctx.drawImage(img, 0, 0, layer.canvas.width, layer.canvas.height);
      const pixels = ctx.getImageData(0, 0, layer.canvas.width, layer.canvas.height);
      const data = pixels.data;
      for (let i = 0; i < data.length; i += 4) {
        const value = data[i] * 0.299 + data[i + 1] * 0.587 + data[i + 2] * 0.114 > 127 ? 255 : 0;
        data[i] = data[i + 1] = data[i + 2] = value;
        data[i + 3] = 255;
      }
      ctx.putImageData(pixels, 0, 0);
      rebuildTint(layer);
      setHasStrokes(true);
      renderComposite();
      URL.revokeObjectURL(url);
    };
    img.onerror = () => { setFormError('Could not load mask PNG.'); URL.revokeObjectURL(url); };
    img.src = url;
  };
  const applyMask = () => {
    const regions = layersRef.current.map((layer) => ({ tag: layer.tag.trim(), instruction: layer.instruction.trim(), ...binaryMask(layer.canvas) }));
    if (regions.some((region) => !region.painted)) return setFormError('Paint an area in every region, or delete empty regions.');
    const tagged = regions.length > 1 || regions.some((region) => region.tag || region.instruction);
    if (tagged && regions.some((region) => !region.tag || !region.instruction)) return setFormError('Give every region a tag and an instruction.');
    if (new Set(regions.map((region) => region.tag.toLowerCase())).size !== regions.length) return setFormError('Use a unique tag for each region.');
    applyImageMask({ baseImage: target.url, ...(tagged
      ? { regions: regions.map(({ tag, instruction, url }) => ({ tag, instruction, mask: url })) }
      : { mask: regions[0].url }) });
    closeMaskEditor();
    target.onApplied?.();
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Edit mask"
      className="fixed inset-0 z-[70] flex items-center justify-center bg-black/80 p-4 backdrop-blur-sm"
    >
      <div className="flex max-h-[92vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-line bg-ink-850 shadow-panel">
        <div className="flex items-center justify-between border-b border-line px-4 py-3">
          <div>
            <h2 className="text-sm font-semibold text-white">Paint Edit Masks</h2>
            <p className="text-[11px] text-white/55">
              Paint over the area to change. Unpainted pixels stay preserved.
              {dimensions ? ` · ${dimensions.width} × ${dimensions.height}` : ""}
            </p>
          </div>
          <button
            type="button"
            onClick={closeMaskEditor}
            aria-label="Close mask editor"
            className="rounded-lg p-1.5 text-white/60 hover:bg-white/10 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2 border-b border-line bg-ink-900/60 px-4 py-2.5">
          <button
            type="button"
            aria-pressed={tool === "brush"}
            onClick={() => setTool("brush")}
            className={cn(
              "flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium",
              tool === "brush" ? "bg-brand text-ink-950" : "bg-ink-700 text-white/75 hover:text-white"
            )}
          >
            <Paintbrush className="h-3.5 w-3.5" /> Brush
          </button>
          <button
            type="button"
            aria-pressed={tool === "eraser"}
            onClick={() => setTool("eraser")}
            className={cn(
              "flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium",
              tool === "eraser" ? "bg-brand text-ink-950" : "bg-ink-700 text-white/75 hover:text-white"
            )}
          >
            <Eraser className="h-3.5 w-3.5" /> Eraser
          </button>
          <label className="ml-2 flex items-center gap-2 text-xs text-white/70">
            <span>Size</span>
            <input
              type="range"
              min={8}
              max={120}
              value={brushSize}
              onChange={(e) => setBrushSize(Number(e.target.value))}
              className="w-24 accent-brand"
            />
          </label>
          <button
            type="button"
            onClick={clearMask}
            className="ml-auto flex items-center gap-1.5 rounded-lg border border-line bg-ink-700 px-2.5 py-1.5 text-xs text-white/75 hover:text-white"
          >
            <RotateCcw className="h-3.5 w-3.5" /> Clear
          </button>
          <input
            ref={fileInputRef}
            type="file"
            accept="image/png,image/jpeg,image/webp"
            className="hidden"
            onChange={(e) => {
              handleUploadMask(e.target.files?.[0]);
              e.target.value = "";
            }}
          />
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            className="flex items-center gap-1.5 rounded-lg border border-line bg-ink-700 px-2.5 py-1.5 text-xs text-white/75 hover:text-white"
          >
            <Upload className="h-3.5 w-3.5" /> Upload mask PNG
          </button>
        </div>

        <div className="border-b border-line px-4 py-3">
          <div className="flex flex-wrap items-center gap-2" aria-label="Mask regions">
            {layers.map((layer, index) => (
              <button type="button" key={layer.color} aria-pressed={selected === index}
                onClick={() => { handlePointerUp(); setSelected(index); }}
                className={cn("flex items-center gap-2 rounded-lg border px-3 py-1.5 text-xs", selected === index ? "border-white/50 bg-white/10 text-white" : "border-line text-white/60")}>
                <span className="h-2.5 w-2.5 rounded-full" style={{ background: layer.color }} />
                {layer.tag || `Region ${index + 1}`}
              </button>
            ))}
            <button type="button" disabled={!dimensions || layers.length >= 4}
              className="rounded-lg px-2 py-1.5 text-xs text-brand disabled:opacity-40"
              onClick={() => {
                handlePointerUp();
                const color = COLORS.find((value) => !layersRef.current.some((layer) => layer.color === value));
                layersRef.current.push(makeLayer(dimensions.width, dimensions.height, color));
                setSelected(layersRef.current.length - 1); syncLayers();
              }}>Add region</button>
            <button type="button" disabled={layers.length <= 1} className="ml-auto text-xs text-red-300 disabled:opacity-40"
              onClick={() => { handlePointerUp(); layersRef.current.splice(selected, 1); setSelected(Math.max(0, selected - 1)); setFormError(''); syncLayers(); renderComposite(); }}>
              Delete region
            </button>
          </div>
          {selectedLayer && <div className="mt-3 grid gap-3 sm:grid-cols-[12rem_1fr]">
            <label className="text-xs text-white/60">Tag name
              <input aria-label="Region tag" maxLength={80} value={selectedLayer.tag} onChange={(e) => updateLayer('tag', e.target.value)}
                placeholder="e.g. Shirt" className="mt-1 w-full rounded-lg border border-line bg-ink-950 px-3 py-2 text-white" />
            </label>
            <label className="text-xs text-white/60">What should happen here?
              <input aria-label="Region instruction" maxLength={2000} value={selectedLayer.instruction} onChange={(e) => updateLayer('instruction', e.target.value)}
                placeholder="e.g. Change to blue linen" className="mt-1 w-full rounded-lg border border-line bg-ink-950 px-3 py-2 text-white" />
            </label>
          </div>}
          <p className="mt-2 text-[11px] text-white/50">Up to 4 regions, applied in order. Each tagged region is a separate paid edit. Leave both fields empty for a single plain mask.</p>
          {formError && <p role="alert" className="mt-2 text-xs text-red-300">{formError}</p>}
        </div>

        <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto bg-ink-950 p-4">
          {loadError ? (
            <p role="alert" className="text-xs text-red-300">{loadError}</p>
          ) : (
            <canvas
              ref={displayCanvasRef}
              onPointerDown={handlePointerDown}
              onPointerMove={handlePointerMove}
              onPointerUp={handlePointerUp}
              onPointerCancel={handlePointerUp}
              className="max-h-[48vh] max-w-full cursor-crosshair touch-none rounded-lg border border-line object-contain"
            />
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
          <button
            type="button"
            onClick={closeMaskEditor}
            className="rounded-xl border border-line bg-ink-700 px-4 py-2 text-xs font-medium text-white/80 hover:text-white"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={!dimensions || !hasStrokes || Boolean(loadError)}
            onClick={applyMask}
            className="rounded-xl bg-brand px-4 py-2 text-xs font-semibold text-ink-950 disabled:cursor-not-allowed disabled:opacity-40"
          >
            Apply mask
          </button>
        </div>
      </div>
    </div>
  );
}
