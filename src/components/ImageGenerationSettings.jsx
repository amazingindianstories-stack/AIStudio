"use client";
import { useState } from "react";
import { capability } from "@/lib/model-registry";
import { useStore } from "@/lib/store";
import { uploadFileDirect } from "@/lib/client-reference-upload";

export function ImageGenerationSettings({ s }) {
  const controls = s.mode === "image" ? capability(s.model, "generationControls", null) : null;
  if (!controls) return null;
  const values = s.imageGenerationOptions || {};
  const update = (patch) => s.setImageGenerationOptions(patch);
  const labels = { thinkingLevel: "Thinking", search: "Search grounding", format: "File format", personGeneration: "People", prominentPeople: "Prominent people", mediaResolution: "Reference detail", responseMode: "Response" };
  const names = { textAndImage: "Text + images", image: "Images", off: "Off", web: "Web", webAndImage: "Web + images", auto: "Auto", png: "PNG", jpeg: "JPEG", MINIMAL: "Minimal", MEDIUM: "Medium", HIGH: "High", ALLOW_ALL: "Allow all", ALLOW_ADULT: "Adults", ALLOW_NONE: "None", ALLOW_PROMINENT_PEOPLE: "Allow", BLOCK_PROMINENT_PEOPLE: "Block", MEDIA_RESOLUTION_LOW: "Low", MEDIA_RESOLUTION_MEDIUM: "Medium", MEDIA_RESOLUTION_HIGH: "High", MEDIA_RESOLUTION_ULTRA_HIGH: "Ultra high" };
  const select = (key) => <label key={key} className="flex items-center justify-between gap-2 text-xs text-white/65">
    {labels[key]}<select aria-label={labels[key]} value={values[key] || ""} onChange={(e) => update({ [key]: e.target.value || undefined })} className="max-w-40 rounded-lg bg-ink-700 px-2 py-1 ring-1 ring-line">
      <option value="">{key === "format" ? "Default (PNG)" : "Default"}</option>{controls[key].map((value) => <option key={value} value={value} disabled={key === "format" && value === "jpeg" && s.imageBackground === "transparent"}>{names[value] || value}</option>)}
    </select>
  </label>;
  const primary = ["thinkingLevel", "search", "format"];
  return <div className="space-y-3">
    {controls.dimensions && <div>
      <label className="flex items-center gap-2 text-xs text-white/65">
        <input type="checkbox" checked={!!values.dimensions} onChange={(e) => update({ dimensions: e.target.checked ? { width: 1024, height: 1024 } : undefined })} />
        Custom pixel dimensions
      </label>
      {values.dimensions && <div className="mt-2 flex gap-2">
        {["width", "height"].map((axis) => <label key={axis} className="text-xs text-muted">{axis === "width" ? "Width" : "Height"}
          <input aria-label={axis === "width" ? "Image width" : "Image height"} type="number" min="1" max="16384" value={values.dimensions[axis]} onChange={(e) => update({ dimensions: { ...values.dimensions, [axis]: Number(e.target.value) } })} className="ml-2 w-20 rounded-lg bg-ink-700 px-2 py-1 ring-1 ring-line" />
        </label>)}
      </div>}
      {values.dimensions && <p className="mt-1 text-[11px] text-muted">0.26 to 4.2 megapixels. Custom dimensions override aspect and resolution.</p>}
    </div>}
    {controls.automaticAspect && !values.dimensions && <label className="flex items-center gap-2 text-xs text-white/65"><input type="checkbox" checked={!!values.automaticAspect} onChange={(e) => update({ automaticAspect: e.target.checked })} />Let the model choose the aspect ratio</label>}
    {primary.filter((key) => controls[key]).map(select)}
    {values.format === "jpeg" && <label className="flex items-center justify-between text-xs text-white/65">JPEG quality<input aria-label="JPEG quality" type="number" min="0" max="100" placeholder="Default" value={values.compressionQuality ?? ""} onChange={(e) => update({ compressionQuality: e.target.value ? Number(e.target.value) : undefined })} className="w-20 rounded-lg bg-ink-700 px-2 py-1 ring-1 ring-line" /></label>}
    {values.search && values.search !== "off" && <p className="text-[11px] text-muted">Search can add charges per query. Google chooses how many queries to run; final cost can exceed the image estimate.</p>}
    {s.resolution === "8K" && <p className="text-[11px] text-muted">8K costs more and can take several minutes.</p>}
    <details className="rounded-lg border border-line p-2"><summary className="cursor-pointer text-xs text-white/65">Advanced generation options</summary><div className="mt-3 space-y-3">
    {Object.keys(labels).filter((key) => controls[key] && !primary.includes(key)).map(select)}
    {controls.includeThoughts && <label className="flex items-center gap-2 text-xs text-white/65"><input type="checkbox" checked={!!values.includeThoughts} onChange={(e) => update({ includeThoughts: e.target.checked })} />Include thinking summaries when available</label>}
    {controls.maxOutputTokens && <label className="flex items-center justify-between text-xs text-white/65">Output token limit<input aria-label="Output token limit" type="number" min="1" max="65536" placeholder="Default" value={values.maxOutputTokens ?? ""} onChange={(e) => update({ maxOutputTokens: e.target.value ? Number(e.target.value) : undefined })} className="w-24 rounded-lg bg-ink-700 px-2 py-1 ring-1 ring-line" /></label>}
    {controls.youtubeUrl && <label className="block text-xs text-white/65">YouTube video reference<input aria-label="YouTube video reference" type="url" placeholder="https://www.youtube.com/watch?v=..." value={values.youtubeUrl || ""} onChange={(e) => update({ youtubeUrl: e.target.value || undefined })} className="mt-1 w-full rounded-lg bg-ink-700 px-2 py-1 ring-1 ring-line" /></label>}
    {controls.systemInstruction && <label className="block text-xs text-white/65">Generation instructions<textarea aria-label="Generation instructions" maxLength="10000" rows="2" placeholder="Optional style or production instructions" value={values.systemInstruction || ""} onChange={(e) => update({ systemInstruction: e.target.value || undefined })} className="mt-1 w-full rounded-lg bg-ink-700 px-2 py-1 ring-1 ring-line" /></label>}
      <MultimodalSettings s={s} />
    </div></details>
  </div>;
}

function MultimodalSettings({ s }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [labels, setLabels] = useState({});
  if (s.mode !== "image" || !capability(s.model, "multimodalImageInputs", false)) return null;
  return <div className="space-y-2 text-xs text-white/65">
    <label className="block">Video or document references<input aria-label="Video or document references" className="mt-1 block max-w-full text-xs" type="file" multiple accept="video/mp4,video/quicktime,video/webm,application/pdf,text/plain" disabled={busy} onChange={async (event) => {
      const files = [...event.target.files]; event.target.value = ""; setBusy(true); setError("");
      try {
        for (const file of files) {
          if (useStore.getState().imageReferenceFiles.length >= 20) throw new Error("Attach at most twenty video or document references.");
          const uploaded = await uploadFileDirect(file, file.type.startsWith("video/") ? "video-reference" : "document-reference");
          s.setImageReferenceFiles([...useStore.getState().imageReferenceFiles, uploaded.ref]);
          setLabels((previous) => ({ ...previous, [uploaded.ref]: file.name }));
        }
      } catch (failure) { setError(failure.message || "Could not attach the reference."); }
      finally { setBusy(false); }
    }} /></label>
    {busy && <p role="status">Uploading reference...</p>}
    {error && <p role="alert" className="text-red-300">{error}</p>}
    {(s.imageReferenceFiles || []).map((ref, index) => <div key={`${ref}-${index}`} className="flex items-center justify-between gap-2"><span className="truncate">{labels[ref] || `Video/document reference ${index + 1}`}</span><button type="button" className="text-white/70 underline" onClick={() => s.setImageReferenceFiles(s.imageReferenceFiles.filter((_, i) => i !== index))}>Remove</button></div>)}
    <p className="text-[11px] text-muted">PDF, plain text or video. Up to 10 videos; 100 MiB total. References add input token charges.</p>
  </div>;
}
