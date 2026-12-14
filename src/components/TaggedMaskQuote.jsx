"use client";
import { useEffect, useState } from 'react';
import { useStore } from '@/lib/store';
import { apiFetch } from '@/lib/api';
import { taggedMaskQuoteRequest } from '@/lib/tagged-mask';
import { formatCost } from '@/lib/format-cost';

/** Estimates the tagged-mask edit (one paid edit per region). Advisory only: submission never waits for it. */
export function TaggedMaskQuote() {
  // A primitive key keeps the selector stable; it covers every input of the quote.
  const key = useStore((s) => taggedMaskQuoteRequest(s)?.key ?? null);
  const [quote, setQuote] = useState(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const request = key ? taggedMaskQuoteRequest(useStore.getState()) : null;
    if (!request) return;
    const controller = new AbortController();
    setQuote(null);
    setFailed(false);
    const timer = setTimeout(async () => {
      try {
        const response = await apiFetch('/api/generate/image/quote', { method: 'POST', signal: controller.signal,
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(request.body) });
        const result = await response.json();
        if (!response.ok) throw new Error();
        if (controller.signal.aborted) return;
        setQuote({ ...result, batch: request.batch });
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }, 250);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [key]);
  if (!key) return null;
  const edits = quote ? quote.generationCount * quote.batch : 0;
  return <span role="status" className="text-[11px] text-white/65">
    {failed ? 'Estimate unavailable' : (quote ? `${edits} paid edit${edits === 1 ? '' : 's'} × ${formatCost(quote.priceCents / quote.generationCount)} ≈ ${formatCost(quote.priceCents * quote.batch)} total` : 'Pricing tagged regions…')}
  </span>;
}
