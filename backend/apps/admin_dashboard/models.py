from django.contrib.postgres.functions import RandomUUID
from django.db import models


class Pricing(models.Model):
    model = models.TextField(primary_key=True)
    unit_cost_cents = models.IntegerField()
    unit = models.TextField()
    notes = models.TextField(null=True)

    class Meta:
        managed = True
        db_table = 'pricing'

class AppSetting(models.Model):
    key = models.TextField(primary_key=True)
    value = models.TextField()
    updated_at = models.BigIntegerField()
    class Meta:
        managed = True
        db_table = 'settings'

class UserLimit(models.Model):
    pk = models.CompositePrimaryKey('user_id', 'key')
    user_id = models.UUIDField()
    key = models.TextField()
    value = models.TextField()
    updated_at = models.BigIntegerField()
    class Meta:
        managed = True
        db_table = 'user_limits'


class ProviderRate(models.Model):
    """One provider list price, effective from a moment: the single rate table every quote, enqueue estimate,
    settlement, reconciliation and backfill reads (apps.generation.provider_cost).

    Rows are append-only history. A price change is a new row for the same key with a later ``effective_from``; the
    row in force for a job is the latest one effective at the job's own time, so past costs never move. A row that is
    not yet effective may be withdrawn. ``unit_cost_cents`` is in US cents per unit (fractions allowed): per million
    tokens, per image or per second. ``max_pixels`` bounds an image output tier (null: no upper bound), and
    ``free_units`` is how many units of a job are not billed (Seedream 5.0 Pro's first input image).
    """
    id = models.UUIDField(primary_key=True, db_default=RandomUUID())
    provider_model = models.TextField()
    component = models.TextField()
    resolution = models.TextField(null=True)
    video_input = models.BooleanField(null=True)
    max_pixels = models.BigIntegerField(null=True)
    unit = models.TextField()
    unit_cost_cents = models.DecimalField(max_digits=14, decimal_places=4)
    free_units = models.IntegerField(default=0, db_default=0)
    effective_from = models.BigIntegerField()
    source_url = models.TextField()
    notes = models.TextField(null=True)
    created_at = models.BigIntegerField()
    created_by = models.UUIDField(null=True)

    class Meta:
        managed = True
        db_table = 'provider_rates'
        constraints = [
            models.UniqueConstraint(fields=['provider_model', 'component', 'resolution', 'video_input', 'max_pixels', 'effective_from'],
                                    name='provider_rates_key_uniq', nulls_distinct=False),
            models.CheckConstraint(condition=models.Q(unit_cost_cents__gte=0) & models.Q(free_units__gte=0) & models.Q(effective_from__gte=0),
                                   name='provider_rates_values_check'),
        ]


class PricePolicy(models.Model):
    """What a user is charged for a model's generation: its provider cost plus ``margin_bps`` (basis points). A model
    without a row has no margin. Each generation keeps the margin in force when it was created (its
    ``price_margin_bps``), so a later change never reprices past work."""
    model = models.TextField(primary_key=True)
    margin_bps = models.IntegerField(default=0, db_default=0)
    notes = models.TextField(null=True)
    updated_at = models.BigIntegerField()
    updated_by = models.UUIDField(null=True)

    class Meta:
        managed = True
        db_table = 'price_policies'
        constraints = [models.CheckConstraint(condition=models.Q(margin_bps__gte=0) & models.Q(margin_bps__lte=100000),
                                              name='price_policies_margin_check')]
