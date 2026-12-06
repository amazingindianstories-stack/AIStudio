"""How sure a generation's recorded provider cost is (generations.cost_basis), and the user price derived from it.

    estimated                      the enqueue estimate: the job has not settled, or its provider reports no usage
    reconciled                     computed from the usage the provider reported for the job (or its own amount)
    billed_failed                  the provider completed and billed the work, but the job failed on Veevee's side
    not_billed                     certain the provider billed nothing (its task failed, or it refused the request
                                   outright before accepting a task); cost 0
    billing_unconfirmed            the provider may have billed (the submission's outcome is unknown, or Veevee
                                   stopped watching the task); the estimate is kept until the provider settles it
    cancelled_before_submission    cancelled before anything was sent; cost 0
    cancelled_billing_unconfirmed  cancelled after a task existed; the estimate is kept until the provider settles it

Zero is recorded only when non-billing is certain. Spend caps, history and admin totals read these states, never
the status alone: a failed job can be billed and a cancelled one can be free.
"""
from django.db.models import F
from django.db.models.functions import Coalesce

ESTIMATED = 'estimated'
RECONCILED = 'reconciled'
BILLED_FAILED = 'billed_failed'
NOT_BILLED = 'not_billed'
BILLING_UNCONFIRMED = 'billing_unconfirmed'
CANCELLED_BEFORE_SUBMISSION = 'cancelled_before_submission'
CANCELLED_BILLING_UNCONFIRMED = 'cancelled_billing_unconfirmed'

ALL = (ESTIMATED, RECONCILED, BILLED_FAILED, NOT_BILLED, BILLING_UNCONFIRMED, CANCELLED_BEFORE_SUBMISSION,
       CANCELLED_BILLING_UNCONFIRMED)
# Costs nothing, certainly.
FREE = frozenset({NOT_BILLED, CANCELLED_BEFORE_SUBMISSION})
# May have been billed; the provider has not said.
UNCONFIRMED = frozenset({BILLING_UNCONFIRMED, CANCELLED_BILLING_UNCONFIRMED})
# Billed although the job did not succeed.
BILLED_UNSUCCESSFUL = frozenset({RECONCILED, BILLED_FAILED})

# The user price of a row in SQL: rows written before price_cents existed are priced at their cost.
PRICE = Coalesce(F('price_cents'), F('cost_cents'))
PRICE_SQL = 'COALESCE(price_cents, cost_cents)'


def price_of(cost_cents, margin_bps, credit_cents=None):
    """The user price for a provider cost at a margin in basis points, half up to whole cents, less any credit and never
    below zero (the database trigger generation_user_price computes the same)."""
    cost = cost_cents or 0
    return max(cost + (cost * (margin_bps or 0) + 5000) // 10000 - (credit_cents or 0), 0)


def item_price(item):
    return price_of(item.cost_cents, getattr(item, 'price_margin_bps', None), getattr(item, 'price_credit_cents', None))


def margin_bps(model):
    """The model's current margin (admin_dashboard.PricePolicy); none set is no margin."""
    from apps.admin_dashboard.models import PricePolicy
    return PricePolicy.objects.filter(model=model).values_list('margin_bps', flat=True).first() or 0


def user_price(model, cost_cents):
    """What a new job of this model at this provider cost is quoted and charged at today."""
    return price_of(cost_cents, margin_bps(model))
