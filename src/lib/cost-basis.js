import { formatCost } from "./format-cost.js";

/**
 * How sure a generation's recorded cost is (backend apps/generation/cost_basis.py). Zero is shown as "not billed"
 * only when the provider certainly billed nothing; a job it may have billed keeps its estimate, marked unconfirmed.
 */
const STATES = {
  estimated: { approximate: true, title: "Estimated from the provider's list prices" },
  reconciled: { title: "Reconciled from provider-reported usage" },
  billed_failed: { title: "The provider completed and billed this job, but it could not be saved" },
  not_billed: { free: true, title: "The provider did not bill this job" },
  cancelled_before_submission: { free: true, title: "Cancelled before it reached the provider; nothing was billed" },
  billing_unconfirmed: {
    approximate: true,
    note: "unconfirmed",
    title: "The provider may have billed this job; the estimate is kept until it confirms",
  },
  cancelled_billing_unconfirmed: {
    approximate: true,
    note: "unconfirmed",
    title: "Cancelled after it reached the provider, which may have billed it; the estimate is kept until it confirms",
  },
};

/** Unknown and legacy values stay estimates; precision must be explicit. */
export function costBasisForGeneration({ costBasis }) {
  return Object.hasOwn(STATES, costBasis) ? costBasis : "estimated";
}

/**
 * A generation's amount as text and a tooltip: by default what the user is charged (its price; rows from before
 * prices read their cost). Admin views pass the provider cost instead.
 */
export function costLabel(item, cents = item.priceCents ?? item.costCents ?? 0) {
  const basis = costBasisForGeneration(item);
  const state = STATES[basis];
  if (state.free) return { basis, text: `${formatCost(0)} · not billed`, title: state.title };
  const text = `${state.approximate ? "≈" : ""}${formatCost(cents)}${state.note ? ` · ${state.note}` : ""}`;
  return { basis, text, title: state.title };
}
