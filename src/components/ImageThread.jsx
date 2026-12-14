"use client";

import { useEffect, useRef, useState } from "react";
import { apiFetch } from "@/lib/api";
import { useStore } from "@/lib/store";

const money = (cents) => `$${(cents / 100).toFixed(2)}`;

/** Each refinement is a separately priced job. Provider receipts never enter requests from this view. */
export function ImageThread({ item }) {
  const actor = useStore((state) => state.currentUser);
  const isAdmin = actor?.role === "admin";
  const owner = Boolean(actor?.id) && actor.id === item?.userId;
  const id = item?.imageThreadId && (owner || isAdmin) ? item.id : null;
  const [thread, setThread] = useState(null);
  const [prompt, setPrompt] = useState("");
  const [quote, setQuote] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const key = useRef(null);
  const parent = thread?.parentId ? thread.items?.find((turn) => turn.id === thread.parentId) : null;
  const parentId = parent?.id;
  const active = Boolean(thread?.items?.some((turn) => ["queued", "running"].includes(turn.status)));
  const canContinue = owner && Boolean(thread?.canContinue) && !active && !(parent?.interactionExpiresAt <= Date.now());

  useEffect(() => {
    if (!id) return undefined;
    let live = true;
    const load = async () => {
      try {
        const response = await apiFetch(`/api/generate/image/thread?id=${encodeURIComponent(id)}`, { cache: "no-store" });
        const data = await response.json();
        if (live && response.ok) setThread(data);
        else if (live) setError(data.error || "Unable to load image thread.");
      } catch { if (live) setError("Unable to load image thread. Try again."); }
    };
    void load();
    const interval = active ? setInterval(load, 2500) : null;
    return () => { live = false; if (interval) clearInterval(interval); };
  }, [id, active]);

  useEffect(() => {
    key.current = null;
    if (!parentId || !prompt.trim() || !canContinue) return undefined;
    let live = true;
    const timer = setTimeout(async () => {
      try {
        const response = await apiFetch("/api/generate/image/follow-up/quote", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ parentId, prompt }),
        });
        const data = await response.json();
        if (live) setQuote(response.ok ? { parentId, prompt, priceCents: data.priceCents } : null);
      } catch { if (live) setQuote(null); }
    }, 300);
    return () => { live = false; clearTimeout(timer); };
  }, [parentId, prompt, canContinue]);

  if (!id) return null;
  const priced = quote?.parentId === parent?.id && quote?.prompt === prompt;

  async function submit(event) {
    event.preventDefault();
    if (busy || !priced || !canContinue) return;
    setBusy(true); setError("");
    key.current ||= crypto.randomUUID();
    try {
      const response = await apiFetch("/api/generate/image/follow-up", {
        method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key.current },
        body: JSON.stringify({ parentId, prompt }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Unable to continue this image.");
      setThread((current) => ({ ...current, items: [...current.items.filter((turn) => turn.id !== data.id), data] }));
      setPrompt(""); setQuote(null); key.current = null;
      void useStore.getState().loadFeed({ force: true });
      void useStore.getState().loadCounts();
    } catch (failure) { setError(failure.message); }
    finally { setBusy(false); }
  }

  async function cancel(turn) {
    setBusy(true); setError("");
    const result = await useStore.getState().cancelGeneration(turn.id);
    if (!result.ok) setError(result.error);
    setBusy(false);
  }

  async function remove() {
    if (!window.confirm("Delete this image thread and its stored provider conversation?")) return;
    setBusy(true); setError("");
    try {
      const response = await apiFetch(`/api/generate/image/thread?id=${encodeURIComponent(id)}`, { method: "DELETE" });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Unable to delete this image thread.");
      setThread({ items: [] });
      useStore.getState().setActiveId(null);
      await useStore.getState().loadFeed({ force: true });
      await useStore.getState().loadCounts();
    } catch (failure) { setError(failure.message); }
    finally { setBusy(false); }
  }

  return <section aria-label="Image refinement thread" className="mb-6 rounded-xl border border-line bg-white/[0.025] p-3">
    <div className="mb-3 flex items-center justify-between gap-2">
      <h3 className="text-sm font-medium text-white/90">Refine this image</h3>
      {isAdmin && <button type="button" disabled={busy || active || !thread?.items?.length} onClick={remove} className="text-xs text-muted hover:text-red-300 disabled:opacity-40">Delete thread</button>}
    </div>
    {!thread && !error && <p role="status" className="text-xs text-muted">Loading thread...</p>}
    <ol className="space-y-3">{thread?.items?.map((turn, index) => <li key={turn.id} className="rounded-lg border border-white/10 p-2.5">
      <p className="mb-1 text-[11px] text-muted">Turn {index + 1} · {turn.status} · {money(turn.priceCents ?? turn.costCents ?? 0)}</p>
      <p className="whitespace-pre-wrap break-words text-sm text-white/80">{turn.prompt}</p>
      {turn.url && <a href={turn.url} target="_blank" rel="noopener noreferrer" className="mt-2 block text-xs text-blue-300 underline">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={turn.url} alt={`Turn ${index + 1}: ${turn.prompt}`} className="mb-1 max-h-40 w-full rounded-md bg-black/20 object-contain" />
        Open turn {index + 1} image
      </a>}
      {turn.error && <p className="mt-1 text-xs text-red-300">{turn.error}</p>}
      {turn.canCancel && <button type="button" disabled={busy} onClick={() => cancel(turn)} className="mt-2 text-xs text-white/70 underline">Cancel turn {index + 1}</button>}
    </li>)}</ol>
    {owner && parent && <form onSubmit={submit} className="mt-3 space-y-2">
      <label className="block text-xs text-muted" htmlFor={`refine-${id}`}>Follow-up instruction</label>
      <textarea id={`refine-${id}`} value={prompt} onChange={(event) => setPrompt(event.target.value)} disabled={busy || !canContinue} rows={3} className="w-full resize-y rounded-lg border border-line bg-black/20 p-2 text-sm text-white outline-none focus:border-white/40 disabled:opacity-40" placeholder="What would you like to change?" />
      <p className="text-[11px] text-muted">{active ? "Wait for the current turn to finish or cancel it." : canContinue ? "Each follow-up is a new paid generation using the same output settings. Session data expires seven days after each turn." : "This session has expired. Generate a new image to continue."}</p>
      <button type="submit" disabled={busy || !canContinue || !prompt.trim() || !priced} className="rounded-lg bg-white px-3 py-2 text-xs font-medium text-black disabled:opacity-30">{busy ? "Submitting..." : priced ? `Refine image · ${money(quote.priceCents)}` : "Refine image"}</button>
    </form>}
    {error && <p role="alert" className="mt-2 text-xs text-red-300">{error}</p>}
  </section>;
}
