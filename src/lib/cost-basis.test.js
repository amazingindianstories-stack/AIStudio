import assert from "node:assert/strict";
import test from "node:test";
import { costBasisForGeneration, costLabel } from "./cost-basis.js";

test("every backend cost basis is kept as sent", () => {
  for (const costBasis of [
    "estimated",
    "reconciled",
    "billed_failed",
    "not_billed",
    "billing_unconfirmed",
    "cancelled_before_submission",
    "cancelled_billing_unconfirmed",
  ]) {
    assert.equal(costBasisForGeneration({ costBasis }), costBasis);
  }
});

test("missing, unknown, and legacy values conservatively remain estimates", () => {
  for (const costBasis of [undefined, null, "", "actual", "unknown", "toString", "__proto__"]) {
    assert.equal(costBasisForGeneration({ costBasis }), "estimated");
  }
});

test("a job the provider certainly did not bill reads $0.00 · not billed", () => {
  for (const costBasis of ["not_billed", "cancelled_before_submission"]) {
    assert.equal(costLabel({ costBasis, costCents: 0, priceCents: 0 }).text, "$0.00 · not billed");
  }
});

test("a job the provider may have billed keeps its estimate, marked unconfirmed", () => {
  assert.equal(costLabel({ costBasis: "billing_unconfirmed", costCents: 284, priceCents: 284 }).text, "≈$2.84 · unconfirmed");
  assert.equal(costLabel({ costBasis: "cancelled_billing_unconfirmed", costCents: 99 }).text, "≈$0.99 · unconfirmed");
});

test("the user is shown the price; a row from before prices shows its cost", () => {
  assert.equal(costLabel({ costBasis: "reconciled", costCents: 200, priceCents: 250 }).text, "$2.50");
  assert.equal(costLabel({ costBasis: "billed_failed", costCents: 317, priceCents: null }).text, "$3.17");
  assert.equal(costLabel({ costBasis: "estimated", costCents: 12 }).text, "≈$0.12");
  assert.equal(costLabel({}).text, "≈$0.00");
});

test("an admin view can label the provider cost instead of the price", () => {
  const item = { costBasis: "billed_failed", costCents: 317, priceCents: 349 };
  assert.equal(costLabel(item, item.costCents).text, "$3.17");
  assert.equal(costLabel({ costBasis: "not_billed", costCents: 0 }, 0).text, "$0.00 · not billed");
});

test("a credited job shows its price after the credit, marked credited, and admin cost views ignore the credit", () => {
  const item = { costBasis: "estimated", costCents: 6, priceCents: 4, priceCreditCents: 2 };
  assert.deepEqual(costLabel(item), {
    basis: "estimated",
    text: "≈$0.04 · credited",
    title: "Estimated from the provider's list prices. Includes a $0.02 credit",
  });
  assert.equal(costLabel(item, item.costCents).text, "≈$0.06");
  assert.equal(costLabel({ ...item, costBasis: "billing_unconfirmed" }).text, "≈$0.04 · unconfirmed · credited");
  assert.equal(costLabel({ ...item, priceCreditCents: null }).text, "≈$0.04");
});
