"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { CheckCircle2, Download, Loader2, Plus, Trash2 } from "lucide-react";
import { apiFetch } from "@/lib/api";
import { apiErrorMessage } from "@/lib/api-error";
import { formatCost } from "@/lib/format-cost";

const COMPONENTS = {
  video_tokens: "Video tokens (per 1M)",
  image_output: "Output image",
  image_input: "Input image",
  video_seconds: "Output second",
};
const RESOLUTIONS = ["480p", "720p", "1080p", "4k"];
const SPEND_MONTHS = 6;
const field =
  "rounded-lg border border-line bg-ink-700 px-2 py-1 text-sm outline-none focus:border-brand/40";

/** Which slice of a model's price a rate row is: resolution and clip rate for video, pixel tier for images. */
export function rateTier(row) {
  if (row.component === "video_tokens") return `${row.resolution} · ${row.videoInput ? "with video input" : "no video input"}`;
  if (row.component === "image_output") {
    return row.maxPixels == null ? "above the lower tiers" : `up to ${Number(row.maxPixels).toLocaleString("en-US")} px`;
  }
  return row.freeUnits ? `first ${row.freeUnits} free` : "";
}

/** A rate row's place in time: the one jobs use now, one scheduled for later, or earlier history. */
export function rateState(row, now = Date.now()) {
  if (row.inForce) return "in force";
  return row.effectiveFrom > now ? "scheduled" : "history";
}

function when(ms) {
  return ms ? new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "launch";
}

async function send(path, options, fallback) {
  const res = await apiFetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const json = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(apiErrorMessage(json, res.status, fallback));
  return json;
}

/**
 * ByteDance pricing: the dated provider rate table every quote and settlement reads, the per-model margin users are
 * charged on top of cost, and recorded spend by invoice month to check against the BytePlus bill.
 */
export function AdminProviderPricing({ rates, policies }) {
  const [rows, setRows] = useState(rates ?? []);
  const [margins, setMargins] = useState(policies ?? []);
  useEffect(() => setRows(rates ?? []), [rates]);
  useEffect(() => setMargins(policies ?? []), [policies]);
  return (
    <div className="space-y-6">
      <ProviderRates rows={rows} onRows={setRows} />
      <PriceMargins rows={margins} onRows={setMargins} />
      <ProviderSpend />
    </div>
  );
}

function Section({ title, children, action }) {
  return (
    <section className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-medium text-white/80">{title}</h3>
        {action}
      </div>
      {children}
    </section>
  );
}

function ProviderRates({ rows, onRows }) {
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(null);
  const models = useMemo(() => [...new Set(rows.map((row) => row.providerModel))].sort(), [rows]);
  const withdraw = async (row) => {
    setBusy(row.id);
    setError(null);
    try {
      const json = await send(`/api/admin/provider-rates?id=${encodeURIComponent(row.id)}`, { method: "DELETE" }, "Could not withdraw this rate.");
      onRows(json.providerRates);
    } catch (problem) {
      setError(problem.message);
    } finally {
      setBusy(null);
    }
  };
  return (
    <Section
      title="ByteDance provider rates"
      action={
        <button
          type="button"
          onClick={() => setAdding((value) => !value)}
          className="inline-flex items-center gap-1.5 rounded-lg border border-line bg-ink-700 px-2.5 py-1 text-xs text-white/80 hover:bg-ink-600"
        >
          <Plus className="h-3.5 w-3.5" /> Add a dated rate
        </button>
      }
    >
      <p className="text-xs text-white/45">
        BytePlus list prices in US cents. Each job is priced at the rates in force when it was sent, so a price change
        is a new row with its effective date and never moves past costs. A scheduled row can be withdrawn before it
        takes effect.
      </p>
      {adding && <RateForm models={models} onSaved={(next) => { onRows(next); setAdding(false); }} onCancel={() => setAdding(false)} />}
      {error && <p role="alert" className="text-xs text-red-300">{error}</p>}
      <div className="scroll-thin overflow-x-auto rounded-xl border border-line">
        <table className="w-full min-w-[760px] text-sm">
          <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
            <tr>
              <th className="px-3 py-2">Provider model</th>
              <th className="px-3 py-2">Component</th>
              <th className="px-3 py-2">Tier</th>
              <th className="px-3 py-2 text-right">Cents</th>
              <th className="px-3 py-2">Effective</th>
              <th className="px-3 py-2">State</th>
              <th className="px-3 py-2"><span className="sr-only">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const state = rateState(row);
              return (
                <tr key={row.id} className={`border-t border-line ${state === "history" ? "text-white/40" : ""}`}>
                  <td className="px-3 py-2 font-mono text-xs">{row.providerModel}</td>
                  <td className="px-3 py-2 text-xs">{COMPONENTS[row.component] ?? row.component}</td>
                  <td className="px-3 py-2 text-xs">{rateTier(row)}</td>
                  <td className="px-3 py-2 text-right tabular-nums">{row.unitCostCents}</td>
                  <td className="px-3 py-2 text-xs">
                    <a href={row.sourceUrl} target="_blank" rel="noreferrer" className="underline decoration-white/20 hover:decoration-white/60" title={row.notes || row.sourceUrl}>
                      {when(row.effectiveFrom)}
                    </a>
                  </td>
                  <td className="px-3 py-2 text-xs">{state}</td>
                  <td className="px-3 py-2 text-right">
                    {state === "scheduled" && (
                      <button
                        type="button"
                        onClick={() => withdraw(row)}
                        disabled={busy === row.id}
                        aria-label={`Withdraw the scheduled ${row.providerModel} rate`}
                        className="rounded p-1 text-white/50 hover:bg-white/10 hover:text-red-300 disabled:opacity-40"
                      >
                        {busy === row.id ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Trash2 className="h-3.5 w-3.5" />}
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Section>
  );
}

function RateForm({ models, onSaved, onCancel }) {
  const [form, setForm] = useState({
    providerModel: models[0] ?? "",
    component: "video_tokens",
    resolution: "720p",
    videoInput: false,
    maxPixels: "",
    unitCostCents: "",
    freeUnits: "0",
    effectiveFrom: "",
    sourceUrl: "",
    notes: "",
  });
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  const set = (key) => (event) => {
    const value = event.target.type === "checkbox" ? event.target.checked : event.target.value;
    setForm((current) => ({ ...current, [key]: value }));
  };
  const submit = async (event) => {
    event.preventDefault();
    setSaving(true);
    setError(null);
    try {
      const body = {
        providerModel: form.providerModel,
        component: form.component,
        resolution: form.component === "video_tokens" ? form.resolution : null,
        videoInput: form.component === "video_tokens" ? form.videoInput : null,
        maxPixels: form.component === "image_output" && form.maxPixels !== "" ? Number(form.maxPixels) : null,
        unitCostCents: form.unitCostCents,
        freeUnits: Number(form.freeUnits || 0),
        // Empty is "now" by the server's clock.
        effectiveFrom: form.effectiveFrom ? new Date(form.effectiveFrom).getTime() : null,
        sourceUrl: form.sourceUrl,
        notes: form.notes,
      };
      const json = await send("/api/admin/provider-rates", { method: "POST", body: JSON.stringify(body) }, "Could not add this rate.");
      onSaved(json.providerRates);
    } catch (problem) {
      setError(problem.message);
    } finally {
      setSaving(false);
    }
  };
  const label = "flex flex-col gap-1 text-xs text-white/55";
  return (
    <form onSubmit={submit} className="grid grid-cols-1 gap-3 rounded-xl border border-line bg-ink-800 p-3 sm:grid-cols-3">
      <label className={label}>
        Provider model
        <select value={form.providerModel} onChange={set("providerModel")} className={field}>
          {models.map((model) => <option key={model} value={model}>{model}</option>)}
        </select>
      </label>
      <label className={label}>
        Component
        <select value={form.component} onChange={set("component")} className={field}>
          {Object.entries(COMPONENTS).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
        </select>
      </label>
      {form.component === "video_tokens" ? (
        <div className="flex items-end gap-3">
          <label className={label}>
            Resolution
            <select value={form.resolution} onChange={set("resolution")} className={field}>
              {RESOLUTIONS.map((value) => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-1.5 pb-1.5 text-xs text-white/70">
            <input type="checkbox" checked={form.videoInput} onChange={set("videoInput")} /> With video input
          </label>
        </div>
      ) : form.component === "image_output" ? (
        <label className={label}>
          Up to pixels (empty for the top tier)
          <input type="number" min="1" step="1" value={form.maxPixels} onChange={set("maxPixels")} className={field} />
        </label>
      ) : (
        <label className={label}>
          Free units per job
          <input type="number" min="0" step="1" value={form.freeUnits} onChange={set("freeUnits")} className={field} />
        </label>
      )}
      <label className={label}>
        Cents per unit
        <input required inputMode="decimal" value={form.unitCostCents} onChange={set("unitCostCents")} className={field} placeholder="e.g. 1170 or 3.5" />
      </label>
      <label className={label}>
        Effective from (empty for now)
        <input type="datetime-local" value={form.effectiveFrom} onChange={set("effectiveFrom")} className={field} />
      </label>
      <label className={label}>
        Source (BytePlus page)
        <input required type="url" value={form.sourceUrl} onChange={set("sourceUrl")} className={field} placeholder="https://" />
      </label>
      <label className={`${label} sm:col-span-2`}>
        Notes
        <input value={form.notes} onChange={set("notes")} className={field} />
      </label>
      <div className="flex items-end justify-end gap-2">
        <button type="button" onClick={onCancel} className="rounded-lg px-3 py-1.5 text-xs text-white/60 hover:bg-white/10">Cancel</button>
        <button type="submit" disabled={saving} className="inline-flex items-center gap-1.5 rounded-lg bg-brand px-3 py-1.5 text-xs font-medium text-ink-900 disabled:opacity-50">
          {saving && <Loader2 className="h-3.5 w-3.5 animate-spin" />} Add rate
        </button>
      </div>
      {error && <p role="alert" className="text-xs text-red-300 sm:col-span-3">{error}</p>}
    </form>
  );
}

/** Margin in basis points from a percent typed by an admin ("12.5" is 1250); null when it is not one. */
export function marginBps(percent) {
  const text = String(percent).trim();
  if (!/^\d+(\.\d{1,2})?$/.test(text)) return null;
  const bps = Math.round(Number(text) * 100);
  return bps <= 100000 ? bps : null;
}

function PriceMargins({ rows, onRows }) {
  const [state, setState] = useState({});
  const save = async (row, value) => {
    const bps = marginBps(value);
    if (bps === row.marginBps) return;
    if (bps === null) {
      setState((current) => ({ ...current, [row.model]: "Enter a percent from 0 to 1000, at most two decimals." }));
      return;
    }
    setState((current) => ({ ...current, [row.model]: "saving" }));
    try {
      const json = await send("/api/admin/price-policies", { method: "POST", body: JSON.stringify({ model: row.model, marginBps: bps }) }, "Could not save this margin.");
      onRows(json.pricePolicies);
      setState((current) => ({ ...current, [row.model]: "saved" }));
    } catch (problem) {
      setState((current) => ({ ...current, [row.model]: problem.message }));
    }
  };
  return (
    <Section title="User price margins">
      <p className="text-xs text-white/45">
        Users are charged a job&apos;s provider cost plus this margin, rounded half up to whole cents. A change applies to
        jobs created afterwards; each job keeps the margin it was created with.
      </p>
      <div className="scroll-thin overflow-x-auto rounded-xl border border-line">
        <table className="w-full min-w-[420px] text-sm">
          <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
            <tr>
              <th className="px-3 py-2">Model</th>
              <th className="px-3 py-2">Margin %</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.model} className="border-t border-line">
                <td className="px-3 py-2 font-medium">{row.model}</td>
                <td className="px-3 py-2">
                  <div className="flex items-center gap-2">
                    <input
                      key={row.marginBps}
                      inputMode="decimal"
                      defaultValue={(row.marginBps / 100).toString()}
                      aria-label={`Margin percent for ${row.model}`}
                      onBlur={(event) => save(row, event.target.value)}
                      className={`${field} w-24`}
                    />
                    {state[row.model] === "saving" && <Loader2 className="h-3.5 w-3.5 animate-spin text-white/40" />}
                    {state[row.model] === "saved" && <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />}
                  </div>
                  {state[row.model] && !["saving", "saved"].includes(state[row.model]) && (
                    <p role="alert" className="mt-1 text-xs text-red-300">{state[row.model]}</p>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Section>
  );
}

function ProviderSpend() {
  const [report, setReport] = useState(null);
  const [error, setError] = useState(null);
  const load = useCallback(async () => {
    try {
      setReport(await send(`/api/admin/provider-spend?months=${SPEND_MONTHS}`, { method: "GET" }, "Could not load spend."));
    } catch (problem) {
      setError(problem.message);
    }
  }, []);
  useEffect(() => {
    load();
  }, [load]);
  return (
    <Section
      title="ByteDance spend by invoice month (UTC+8)"
      action={
        <a
          href={`/api/admin/provider-spend?months=${SPEND_MONTHS}&format=csv`}
          className="inline-flex items-center gap-1.5 rounded-lg border border-line bg-ink-700 px-2.5 py-1 text-xs text-white/80 hover:bg-ink-600"
        >
          <Download className="h-3.5 w-3.5" /> CSV
        </a>
      }
    >
      <p className="text-xs text-white/45">
        Recorded provider cost per BytePlus product, by the bill&apos;s own month, deleted jobs included, to check against
        the invoice. Unconfirmed jobs may or may not have been billed and are not in the cost.
      </p>
      {error && <p role="alert" className="text-xs text-red-300">{error}</p>}
      <div className="scroll-thin overflow-x-auto rounded-xl border border-line">
        <table className="w-full min-w-[720px] text-sm">
          <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
            <tr>
              <th className="px-3 py-2">Month</th>
              <th className="px-3 py-2">Product</th>
              <th className="px-3 py-2 text-right">Billed jobs</th>
              <th className="px-3 py-2 text-right">Cost</th>
              <th className="px-3 py-2 text-right">Charged</th>
              <th className="px-3 py-2 text-right">Unconfirmed</th>
              <th className="px-3 py-2 text-right">Not billed</th>
            </tr>
          </thead>
          <tbody>
            {!report && !error && (
              <tr><td colSpan={7} className="px-3 py-3 text-xs text-muted">Loading…</td></tr>
            )}
            {report?.rows.length === 0 && (
              <tr><td colSpan={7} className="px-3 py-3 text-xs text-muted">No ByteDance jobs in the last {SPEND_MONTHS} months.</td></tr>
            )}
            {report?.rows.map((row) => (
              <tr key={`${row.month}-${row.product}`} className="border-t border-line">
                <td className="px-3 py-2 tabular-nums">{row.month}</td>
                <td className="px-3 py-2 text-xs" title={row.models.map((model) => `${model.model}: ${formatCost(model.costCents)}`).join("\n")}>
                  {row.product}
                </td>
                <td className="px-3 py-2 text-right tabular-nums">{row.jobs.toLocaleString()}</td>
                <td className="px-3 py-2 text-right tabular-nums">
                  {formatCost(row.costCents)}
                  {row.deletedCostCents > 0 && <span className="block text-[10px] text-muted">{formatCost(row.deletedCostCents)} deleted</span>}
                </td>
                <td className="px-3 py-2 text-right tabular-nums">{formatCost(row.priceCents)}</td>
                <td className="px-3 py-2 text-right tabular-nums">
                  {row.unconfirmedJobs > 0 ? `${row.unconfirmedJobs} · ≈${formatCost(row.unconfirmedCostCents)}` : "0"}
                </td>
                <td className="px-3 py-2 text-right tabular-nums">{row.notBilledJobs}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Section>
  );
}
