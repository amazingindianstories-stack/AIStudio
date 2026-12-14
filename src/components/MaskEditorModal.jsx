"use client";

import { useEffect, useRef, useState } from "react";
import { Eraser, Paintbrush, RotateCcw, Upload, X } from "lucide-react";
import { useStore } from "@/lib/store";
import { pickerModels, supportsMaskEditing } from "@/lib/config";
import { cn } from "@/lib/utils";

/**
 * Interactive binary mask editor for hard mask-based editing (BASE_IMAGE + MASK).
 * White pixels in the exported PNG mark editable regions; black pixels preserve the base image.
 */
export function MaskEditorModal() {
  const target = useStore((s) => s.maskEditorTarget);
  const closeMaskEditor = useStore((s) => s.closeMaskEditor);
  const setImageMask = useStore((s) => s.setImageMask);
  const setMode = useStore((s) => s.setMode);
  const setModel = useStore((s) => s.setModel);
  const model = useStore((s) => s.model);
  const availableModelIds = useStore((s) => s.availableModelIds);

  const displayCanvasRef = useRef(null);
  const maskCanvasRef = useRef(null);
  const baseImageRef = useRef(null);
  const fileInputRef = useRef(null);
  const drawingRef = useRef(false);
  const lastPointRef = useRef(null);

  const [tool, setTool] = useState("brush");
  const [brushSize, setBrushSize] = useState(40);
  const [hasStrokes, setHasStrokes] = useState(false);
  const [dimensions, setDimensions] = useState(null);
  const [loadError, setLoadError] = useState("");

  const renderComposite = () => {
    const display = displayCanvasRef.current;
    const mask = maskCanvasRef.current;
    const img = baseImageRef.current;
    if (!display || !mask || !img) return;
    const ctx = display.getContext("2d");
    ctx.clearRect(0, 0, display.width, display.height);
    ctx.drawImage(img, 0, 0, display.width, display.height);

    // Tint white mask pixels with a translucent red overlay for clear visibility.
    const overlay = document.createElement("canvas");
    overlay.width = display.width;
    overlay.height = display.height;
    const octx = overlay.getContext("2d");
    octx.drawImage(mask, 0, 0, display.width, display.height);
    const imgData = octx.getImageData(0, 0, overlay.width, overlay.height);
    const data = imgData.data;
    for (let i = 0; i < data.length; i += 4) {
      if (data[i] > 127) {
        data[i] = 239;
        data[i + 1] = 68;
        data[i + 2] = 68;
        data[i + 3] = 145;
      } else {
        data[i + 3] = 0;
      }
    }
    octx.putImageData(imgData, 0, 0);
    ctx.drawImage(overlay, 0, 0);
  };

  useEffect(() => {
    if (!target?.url) return;
    let cancelled = false;
    setLoadError("");
    setHasStrokes(false);
    setDimensions(null);

    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      if (cancelled) return;
      baseImageRef.current = img;
      const w = img.naturalWidth || 1024;
      const h = img.naturalHeight || 1024;
      setDimensions({ width: w, height: h });

      const display = displayCanvasRef.current;
      const mask = document.createElement("canvas");
      mask.width = w;
      mask.height = h;
      const mctx = mask.getContext("2d");
      mctx.fillStyle = "#000000";
      mctx.fillRect(0, 0, w, h);
      maskCanvasRef.current = mask;

      if (display) {
        display.width = w;
        display.height = h;
      }

      if (target.existingMask) {
        const maskImg = new Image();
        maskImg.onload = () => {
          if (cancelled) return;
          mctx.drawImage(maskImg, 0, 0, w, h);
          setHasStrokes(true);
          renderComposite();
        };
        maskImg.src = target.existingMask;
      } else {
        renderComposite();
      }
    };
    img.onerror = () => {
      if (!cancelled) setLoadError("Could not load image for mask editing.");
    };
    img.src = target.url;

    return () => {
      cancelled = true;
    };
  }, [target]);

  if (!target) return null;

  const canvasPoint = (e) => {
    const display = displayCanvasRef.current;
    if (!display) return null;
    const rect = display.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    return {
      x: ((e.clientX - rect.left) / rect.width) * display.width,
      y: ((e.clientY - rect.top) / rect.height) * display.height,
    };
  };

  const paintSegment = (from, to) => {
    const mask = maskCanvasRef.current;
    if (!mask) return;
    const mctx = mask.getContext("2d");
    const scale = Math.max(mask.width, mask.height) / 1024;
    mctx.strokeStyle = tool === "brush" ? "#ffffff" : "#000000";
    mctx.fillStyle = tool === "brush" ? "#ffffff" : "#000000";
    mctx.lineWidth = brushSize * Math.max(0.5, scale);
    mctx.lineCap = "round";
    mctx.lineJoin = "round";
    mctx.beginPath();
    mctx.moveTo(from.x, from.y);
    mctx.lineTo(to.x, to.y);
    mctx.stroke();
    setHasStrokes(true);
    renderComposite();
  };

  const handlePointerDown = (e) => {
    const pt = canvasPoint(e);
    if (!pt) return;
    e.currentTarget.setPointerCapture?.(e.pointerId);
    drawingRef.current = true;
    lastPointRef.current = pt;
    paintSegment(pt, pt);
  };

  const handlePointerMove = (e) => {
    if (!drawingRef.current) return;
    const pt = canvasPoint(e);
    if (!pt) return;
    paintSegment(lastPointRef.current || pt, pt);
    lastPointRef.current = pt;
  };

  const handlePointerUp = () => {
    drawingRef.current = false;
    lastPointRef.current = null;
  };

  const clearMask = () => {
    const mask = maskCanvasRef.current;
    if (!mask) return;
    const mctx = mask.getContext("2d");
    mctx.fillStyle = "#000000";
    mctx.fillRect(0, 0, mask.width, mask.height);
    setHasStrokes(false);
    renderComposite();
  };

  const handleUploadMask = (file) => {
    if (!file || !maskCanvasRef.current) return;
    const reader = new FileReader();
    reader.onload = () => {
      const img = new Image();
      img.onload = () => {
        const mask = maskCanvasRef.current;
        const mctx = mask.getContext("2d");
        mctx.fillStyle = "#000000";
        mctx.fillRect(0, 0, mask.width, mask.height);
        mctx.drawImage(img, 0, 0, mask.width, mask.height);
        // Binarize to pure black/white as required by NB3 hard mask editing.
        const imgData = mctx.getImageData(0, 0, mask.width, mask.height);
        const data = imgData.data;
        for (let i = 0; i < data.length; i += 4) {
          const lum = data[i] * 0.299 + data[i + 1] * 0.587 + data[i + 2] * 0.114;
          const v = lum > 127 ? 255 : 0;
          data[i] = v;
          data[i + 1] = v;
          data[i + 2] = v;
          data[i + 3] = 255;
        }
        mctx.putImageData(imgData, 0, 0);
        setHasStrokes(true);
        renderComposite();
      };
      img.src = reader.result;
    };
    reader.readAsDataURL(file);
  };

  const applyMask = () => {
    const mask = maskCanvasRef.current;
    if (!mask) return;
    const maskDataUrl = mask.toDataURL("image/png");
    setImageMask({ baseImage: target.url, mask: maskDataUrl });
    setMode("image");
    if (!supportsMaskEditing(model)) {
      const maskModel = pickerModels(availableModelIds, "image").find((m) => supportsMaskEditing(m.name));
      if (maskModel) setModel(maskModel.name);
    }
    closeMaskEditor();
    target.onApplied?.();
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Edit mask"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4 backdrop-blur-sm"
    >
      <div className="flex max-h-[92vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-line bg-ink-850 shadow-panel">
        <div className="flex items-center justify-between border-b border-line px-4 py-3">
          <div>
            <h2 className="text-sm font-semibold text-white">Paint Edit Mask</h2>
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
              className="max-h-[65vh] max-w-full cursor-crosshair touch-none rounded-lg border border-line object-contain"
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
            disabled={!hasStrokes || Boolean(loadError)}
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
