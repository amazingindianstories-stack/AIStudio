"use client";
import { useEffect, useState } from 'react';
import { useStore } from '@/lib/store';
import { apiFetch } from '@/lib/api';
import { taggedMaskQuoteRequest } from '@/lib/tagged-mask';
import { formatCost } from '@/lib/format-cost';

/** Prices the tagged-mask edit (one paid edit per region) and records the reviewed quote the store requires before submitting. */
export function TaggedMaskQuote() {
  // A primitive key keeps the selector stable; it covers every input of the quote.
  const key = useStore((s) => taggedMaskQuoteRequest(s)?.key ?? null);
  const [quote, setQuote] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const request = key ? taggedMaskQuoteRequest(useStore.getState()) : null;
    if (!request) return;
    const controller = new AbortController();
    setQuote(null);
    setError('');
    const timer = setTimeout(async () => {
      try {
        const response = await apiFetch('/api/generate/image/quote', { method: 'POST', signal: controller.signal,
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(request.body) });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Cost estimate unavailable.');
        if (controller.signal.aborted) return;
        setQuote({ ...result, batch: request.batch });
        useStore.setState({ maskQuote: { key: request.key, ...result } });
      } catch (failure) {
        if (!controller.signal.aborted) setError(failure.message);
      }
    }, 250);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [key]);
  if (!key) return null;
  return <span role="status" className="text-[11px] text-white/65">
    {error || (quote ? `${quote.generationCount * quote.batch} paid edits × ${formatCost(quote.priceCents / quote.generationCount)} ≈ ${formatCost(quote.priceCents * quote.batch)} total` : 'Pricing tagged regions…')}
  </span>;
}
