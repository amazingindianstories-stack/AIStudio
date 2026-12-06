"""A user-price credit beside the provider cost, and the audit of every credit given.

price_credit_cents lowers what the user is charged without touching cost_cents, which stays what the provider billed.
The trigger now prices a row as cost + margin - credit, never below zero, and also runs when the credit changes.

Additive and safe with old and new code side by side: one nullable column with no default and no backfill (a catalog-only
change), one new table with its grants, and the trigger function replaced in place. Old code never reads or writes the
credit; every row it writes has none, so the trigger prices it exactly as before. Recreating the trigger and adding the
column take a brief lock on generations; nothing scans or rewrites it. The lock wait is bounded, so a long transaction
makes the migration fail and retry instead of queueing every writer behind it.
"""
import apps.common.indexes
import django.contrib.postgres.functions
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
CREDIT_CHECK = """
ALTER TABLE generations ADD CONSTRAINT generations_price_credit_cents_check
    CHECK (price_credit_cents IS NULL OR price_credit_cents > 0) NOT VALID;
"""
UNCREDIT_CHECK = 'ALTER TABLE generations DROP CONSTRAINT IF EXISTS generations_price_credit_cents_check;'
PRICE = """
CREATE OR REPLACE FUNCTION generation_user_price() RETURNS trigger AS $$
BEGIN
    -- A row keeps the margin in force when it was created; later policy changes never reprice it.
    IF TG_OP = 'INSERT' AND NEW.price_margin_bps IS NULL THEN
        SELECT margin_bps INTO NEW.price_margin_bps FROM price_policies WHERE model = NEW.model;
        NEW.price_margin_bps := COALESCE(NEW.price_margin_bps, 0);
    END IF;
    -- Half-up whole cents, less any credit, never below zero, as apps.generation.cost_basis.price_of computes in Python.
    NEW.price_cents := GREATEST(NEW.cost_cents + (NEW.cost_cents::bigint * COALESCE(NEW.price_margin_bps, 0) + 5000) / 10000
                                - COALESCE(NEW.price_credit_cents, 0), 0);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public;
CREATE OR REPLACE TRIGGER trg_generation_user_price BEFORE INSERT OR UPDATE OF cost_cents, price_cents, price_margin_bps, price_credit_cents
    ON generations FOR EACH ROW EXECUTE FUNCTION generation_user_price();
"""
UNPRICE = """
CREATE OR REPLACE FUNCTION generation_user_price() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'INSERT' AND NEW.price_margin_bps IS NULL THEN
        SELECT margin_bps INTO NEW.price_margin_bps FROM price_policies WHERE model = NEW.model;
        NEW.price_margin_bps := COALESCE(NEW.price_margin_bps, 0);
    END IF;
    NEW.price_cents := NEW.cost_cents + (NEW.cost_cents::bigint * COALESCE(NEW.price_margin_bps, 0) + 5000) / 10000;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public;
CREATE OR REPLACE TRIGGER trg_generation_user_price BEFORE INSERT OR UPDATE OF cost_cents, price_cents, price_margin_bps
    ON generations FOR EACH ROW EXECUTE FUNCTION generation_user_price();
"""
GRANTS = """
DO $$
DECLARE r TEXT;
BEGIN
    FOREACH r IN ARRAY ARRAY['goal4_green_preview_api', 'goal4_green_preview_worker'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname=r) THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON generation_price_credits TO %I', r);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='goal4_green_history_writer') THEN
        GRANT SELECT ON generation_price_credits TO goal4_green_history_writer;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [('generation', '0015_generation_price_and_cost_records')]
    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, migrations.RunSQL.noop),
        migrations.AddField(model_name='generation', name='price_credit_cents', field=models.IntegerField(null=True)),
        migrations.RunSQL(CREDIT_CHECK, UNCREDIT_CHECK),
        migrations.RunSQL(PRICE, UNPRICE),
        migrations.CreateModel(
            name='GenerationPriceCredit',
            fields=[
                ('id', models.UUIDField(db_default=django.contrib.postgres.functions.RandomUUID(), primary_key=True, serialize=False)),
                ('run_id', models.UUIDField()),
                ('generation_id', models.UUIDField()),
                ('user_id', models.UUIDField(null=True)),
                ('credit_cents', models.IntegerField()),
                ('price_before_cents', models.IntegerField()),
                ('price_after_cents', models.IntegerField()),
                ('reason', models.TextField()),
                ('actor', models.TextField()),
                ('applied_at', models.BigIntegerField()),
                ('reverted_at', models.BigIntegerField(null=True)),
            ],
            options={
                'db_table': 'generation_price_credits',
                'indexes': [apps.common.indexes.PostgreSQLIndex(fields=['generation_id'], name='generation_price_credits_gen_idx')],
                'constraints': [models.UniqueConstraint(fields=('run_id', 'generation_id'), name='generation_price_credits_run_uniq')],
            },
        ),
        migrations.RunSQL(GRANTS, migrations.RunSQL.noop),
    ]
