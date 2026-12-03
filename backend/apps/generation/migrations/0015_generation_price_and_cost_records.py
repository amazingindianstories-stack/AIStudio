"""User price beside provider cost, provider usage, the billing-check stamp, deleted-cost tombstones and the audit of
cost corrections.

Additive and safe with old and new code side by side: four nullable columns with no default and no backfill (catalog-only
changes), two new tables with their grants, and a trigger that derives price_cents from cost_cents on every write, so
rows written by code that predates the columns still get a consistent price. Rows from before the migration keep a null
price and read it as their cost. Creating the trigger takes a brief lock on generations; nothing scans or rewrites it.
"""
import apps.common.indexes
import apps.generation.models
import django.contrib.postgres.functions
from django.db import migrations, models

PRICE = """
CREATE FUNCTION generation_user_price() RETURNS trigger AS $$
BEGIN
    -- A row keeps the margin in force when it was created; later policy changes never reprice it.
    IF TG_OP = 'INSERT' AND NEW.price_margin_bps IS NULL THEN
        SELECT margin_bps INTO NEW.price_margin_bps FROM price_policies WHERE model = NEW.model;
        NEW.price_margin_bps := COALESCE(NEW.price_margin_bps, 0);
    END IF;
    -- Half-up whole cents, as apps.generation.cost_basis.price_of computes in Python.
    NEW.price_cents := NEW.cost_cents + (NEW.cost_cents::bigint * COALESCE(NEW.price_margin_bps, 0) + 5000) / 10000;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public;
-- It runs as its owner (the migration role), so every role that writes generations prices rows without a grant on
-- price_policies.
CREATE TRIGGER trg_generation_user_price BEFORE INSERT OR UPDATE OF cost_cents, price_cents, price_margin_bps
    ON generations FOR EACH ROW EXECUTE FUNCTION generation_user_price();
"""
UNPRICE = """
DROP TRIGGER IF EXISTS trg_generation_user_price ON generations;
DROP FUNCTION IF EXISTS generation_user_price();
"""
GRANTS = """
DO $$
DECLARE r TEXT;
BEGIN
    FOREACH r IN ARRAY ARRAY['goal4_green_preview_api', 'goal4_green_preview_worker'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname=r) THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON deleted_generation_costs, generation_cost_adjustments TO %I', r);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='goal4_green_history_writer') THEN
        GRANT SELECT ON deleted_generation_costs, generation_cost_adjustments TO goal4_green_history_writer;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [('generation', '0014_generation_media_missing_at'), ('admin_dashboard', '0004_provider_rates')]
    operations = [
        migrations.AddField(model_name='generation', name='price_cents', field=apps.generation.models.TriggerSetIntegerField(null=True)),
        migrations.AddField(model_name='generation', name='price_margin_bps', field=apps.generation.models.TriggerSetIntegerField(null=True)),
        migrations.AddField(model_name='generation', name='provider_usage', field=models.JSONField(null=True)),
        migrations.AddField(model_name='generation', name='cost_checked_at', field=models.BigIntegerField(null=True)),
        migrations.RunSQL(PRICE, UNPRICE),
        migrations.CreateModel(
            name='DeletedGenerationCost',
            fields=[
                ('generation_id', models.UUIDField(primary_key=True, serialize=False)),
                ('user_id', models.UUIDField(null=True)),
                ('kind', models.TextField()),
                ('model', models.TextField()),
                ('provider_model', models.TextField(null=True)),
                ('status', models.TextField()),
                ('resolution', models.TextField(null=True)),
                ('duration', models.IntegerField(null=True)),
                ('task_id', models.TextField(null=True)),
                ('cost_cents', models.IntegerField()),
                ('price_cents', models.IntegerField()),
                ('cost_basis', models.TextField()),
                ('provider_usage', models.JSONField(null=True)),
                ('created_via', models.TextField(null=True)),
                ('mcp_token_id', models.UUIDField(null=True)),
                ('mcp_client_id', models.UUIDField(null=True)),
                ('created_at', models.BigIntegerField()),
                ('billed_at', models.BigIntegerField()),
                ('deleted_at', models.BigIntegerField()),
                ('deleted_by', models.UUIDField(null=True)),
            ],
            options={
                'db_table': 'deleted_generation_costs',
                'indexes': [apps.common.indexes.PostgreSQLIndex(fields=['billed_at'], name='deleted_generation_costs_billed_idx'),
                            apps.common.indexes.PostgreSQLIndex(fields=['created_at'], name='deleted_generation_costs_created_idx')],
            },
        ),
        migrations.CreateModel(
            name='GenerationCostAdjustment',
            fields=[
                ('id', models.UUIDField(db_default=django.contrib.postgres.functions.RandomUUID(), primary_key=True, serialize=False)),
                ('run_id', models.UUIDField()),
                ('generation_id', models.UUIDField()),
                ('category', models.TextField()),
                ('before', models.JSONField()),
                ('after', models.JSONField()),
                ('applied_at', models.BigIntegerField()),
                ('reverted_at', models.BigIntegerField(null=True)),
            ],
            options={
                'db_table': 'generation_cost_adjustments',
                'indexes': [apps.common.indexes.PostgreSQLIndex(fields=['generation_id'], name='generation_cost_adjustments_gen_idx')],
                'constraints': [models.UniqueConstraint(fields=('run_id', 'generation_id'), name='generation_cost_adjustments_run_uniq')],
            },
        ),
        migrations.RunSQL(GRANTS, migrations.RunSQL.noop),
    ]
