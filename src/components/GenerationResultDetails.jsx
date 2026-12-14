"use client";
import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import { SearchSuggestions } from "./SearchSuggestions";

/** Text, thinking summaries, extra images and grounding of one image result, read only while its detail view is open. */
export function GenerationResultDetails({ item }) {
  const id = item?.kind === "image" && item.status === "succeeded" && item.imageGenerationOptions ? item.id : null;
  const [loaded, setLoaded] = useState(null);
  useEffect(() => {
    if (!id) return undefined;
    let live = true;
    apiFetch(`/api/history?ids=${encodeURIComponent(id)}&detail=1`, { cache: "no-store" })
      .then((res) => (res.ok ? res.json() : null))
      .then((json) => { if (live) setLoaded({ id, detail: json?.items?.[0] ?? null }); })
      .catch(() => {});
    return () => { live = false; };
  }, [id]);
  const detail = id && loaded?.id === id ? loaded.detail : null;
  if (!detail) return null;
  const sources = detail.groundingSources || [];
  return <>
    {detail.generatedText && <p className="mb-4 whitespace-pre-wrap text-sm text-white/75">{detail.generatedText}</p>}
    {detail.thoughtSummaries?.length > 0 && <details className="mb-4 text-xs text-muted"><summary>Thinking summaries</summary><p className="mt-2 whitespace-pre-wrap">{detail.thoughtSummaries.join("\n\n")}</p></details>}
    {detail.additionalImages?.length > 0 && <div className="mb-4 space-y-2"><p className="text-xs text-muted">Additional generated images</p>{detail.additionalImages.map((image) => <a key={image.url} href={image.url} target="_blank" rel="noopener noreferrer" className="block text-xs text-blue-300 underline">Open generated image ({image.width} x {image.height})</a>)}</div>}
    {(sources.length > 0 || detail.searchEntryPoint) && <div className="mb-5">
      <p className="mb-2 text-xs font-medium text-muted">Google Search sources</p>
      <SearchSuggestions html={detail.searchEntryPoint} />
      {detail.groundingSupports?.length > 0 && <div className="mb-2 space-y-2 text-xs text-white/65">{detail.groundingSupports.map((support, index) => <p key={index}>{support.text}{support.sourceIndices.map((sourceIndex) => {
        const source = sources.find((entry) => entry.chunkIndex === sourceIndex);
        return source ? <a key={sourceIndex} href={source.url} target="_blank" rel="noopener noreferrer" className="ml-1 text-blue-300 underline">[{sourceIndex + 1}]</a> : null;
      })}</p>)}</div>}
      <ul className="space-y-1 text-xs">{sources.map((source, index) => <li key={`${source.url}-${index}`}><a href={source.url} target="_blank" rel="noopener noreferrer" className="text-blue-300 underline">{source.title}</a></li>)}</ul>
    </div>}
  </>;
}
