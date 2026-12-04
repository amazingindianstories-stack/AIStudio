"""Provider list prices as dated data (provider_rates) and the per-model user price policy (price_policies).

Additive: two new tables, their grants and the ByteDance rates in force since launch. Nothing existing changes, so
code that predates them keeps running beside code that reads them. The seed is frozen here, not imported, so a later
edit to a rate is a new row with its own effective date rather than a changed migration.
"""
import django.contrib.postgres.functions
from django.db import migrations, models

PRICING = 'https://ai.byteplus.com/ark/region:ap-southeast-1/docs/model-pricing.md'
SEEDREAM_55 = 'https://ai.byteplus.com/ark/region:ap-southeast-1/docs/seedream-5-5.md'
OMNIHUMAN = 'https://www.byteplus.com/en/product/OmniHuman'
READ = 'Read 2026-12-03.'

# (provider model, resolution, no-video-input cents per million tokens, with-video-input cents per million tokens)
VIDEO = [('dreamina-seedance-2-5-260628', '480p', '1070', '640'), ('dreamina-seedance-2-5-260628', '720p', '1070', '640'),
         ('dreamina-seedance-2-5-260628', '1080p', '1170', '700'), ('dreamina-seedance-2-5-260628', '4k', '470', '290'),
         ('dreamina-seedance-2-0-260128', '480p', '700', '430'), ('dreamina-seedance-2-0-260128', '720p', '700', '430'),
         ('dreamina-seedance-2-0-260128', '1080p', '770', '470'), ('dreamina-seedance-2-0-260128', '4k', '400', '240'),
         ('dreamina-seedance-2-0-fast-260128', '480p', '560', '330'), ('dreamina-seedance-2-0-fast-260128', '720p', '560', '330'),
         ('dreamina-seedance-2-0-mini-260615', '480p', '350', '210'), ('dreamina-seedance-2-0-mini-260615', '720p', '350', '210')]
# (provider model, component, max pixels, unit, cents, free units, source, notes)
OTHER = [('dola-seedream-5-5-261028', 'image_output', 2601123, 'per_image', '2.0', 0, SEEDREAM_55,
          'Each output image (the base image and every layer) at its own pixel tier: up to 2,601,123.84 pixels.'),
         ('dola-seedream-5-5-261028', 'image_output', 4624220, 'per_image', '3.5', 0, SEEDREAM_55,
          'Each output image above 2,601,123.84 and up to 4,624,220.16 pixels.'),
         ('dola-seedream-5-5-261028', 'image_output', 8294400, 'per_image', '7.9', 0, SEEDREAM_55,
          'Each output image above 4,624,220.16 and up to 8,294,400 pixels.'),
         ('dola-seedream-5-5-261028', 'image_input', None, 'per_image', '0.8', 0, SEEDREAM_55, 'Every input image.'),
         ('dola-seedream-5-0-pro-260628', 'image_output', 2610000, 'per_image', '4.5', 0, PRICING,
          'Output images up to 2.61 megapixels.'),
         ('dola-seedream-5-0-pro-260628', 'image_output', None, 'per_image', '9.0', 0, PRICING,
          'Output images above 2.61 megapixels.'),
         ('dola-seedream-5-0-pro-260628', 'image_input', None, 'per_image', '0.3', 1, PRICING,
          'Each input image after the first, which is free.'),
         ('realman_avatar_picture_omni20_cv', 'video_seconds', None, 'per_second', '7.0', 0, OMNIHUMAN,
          'OmniHuman 2.0 by output second ($0.07 per second, the BytePlus list price).')]

GRANTS = """
DO $$
DECLARE r TEXT;
BEGIN
    FOREACH r IN ARRAY ARRAY['goal4_green_preview_api', 'goal4_green_preview_worker'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname=r) THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON provider_rates, price_policies TO %I', r);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='goal4_green_history_writer') THEN
        GRANT SELECT ON provider_rates, price_policies TO goal4_green_history_writer;
    END IF;
END $$;
"""


def seed(apps, schema_editor):
    from decimal import Decimal
    import time
    ProviderRate = apps.get_model('admin_dashboard', 'ProviderRate')
    now = int(time.time() * 1000)
    rows = []
    for provider_model, resolution, plain, with_video in VIDEO:
        for video_input, cents in ((False, plain), (True, with_video)):
            rows.append(ProviderRate(provider_model=provider_model, component='video_tokens', resolution=resolution,
                                     video_input=video_input, unit='per_million_tokens', unit_cost_cents=Decimal(cents),
                                     effective_from=0, source_url=PRICING, created_at=now,
                                     notes=('With video input. ' if video_input else 'No video input. ') + READ))
    for provider_model, component, max_pixels, unit, cents, free, source, notes in OTHER:
        rows.append(ProviderRate(provider_model=provider_model, component=component, max_pixels=max_pixels, unit=unit,
                                 unit_cost_cents=Decimal(cents), free_units=free, effective_from=0, source_url=source,
                                 created_at=now, notes=notes + ' ' + READ))
    ProviderRate.objects.bulk_create(rows, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [('admin_dashboard', '0003_railway_v2_pricing')]
    operations = [
        migrations.CreateModel(
            name='ProviderRate',
            fields=[
                ('id', models.UUIDField(primary_key=True, serialize=False, db_default=django.contrib.postgres.functions.RandomUUID())),
                ('provider_model', models.TextField()),
                ('component', models.TextField()),
                ('resolution', models.TextField(null=True)),
                ('video_input', models.BooleanField(null=True)),
                ('max_pixels', models.BigIntegerField(null=True)),
                ('unit', models.TextField()),
                ('unit_cost_cents', models.DecimalField(max_digits=14, decimal_places=4)),
                ('free_units', models.IntegerField(default=0, db_default=0)),
                ('effective_from', models.BigIntegerField()),
                ('source_url', models.TextField()),
                ('notes', models.TextField(null=True)),
                ('created_at', models.BigIntegerField()),
                ('created_by', models.UUIDField(null=True)),
            ],
            options={'db_table': 'provider_rates', 'managed': True, 'constraints': [
                models.UniqueConstraint(fields=['provider_model', 'component', 'resolution', 'video_input', 'max_pixels', 'effective_from'],
                                        name='provider_rates_key_uniq', nulls_distinct=False),
                models.CheckConstraint(condition=models.Q(unit_cost_cents__gte=0) & models.Q(free_units__gte=0) & models.Q(effective_from__gte=0),
                                       name='provider_rates_values_check')]},
        ),
        migrations.CreateModel(
            name='PricePolicy',
            fields=[
                ('model', models.TextField(primary_key=True, serialize=False)),
                ('margin_bps', models.IntegerField(default=0, db_default=0)),
                ('notes', models.TextField(null=True)),
                ('updated_at', models.BigIntegerField()),
                ('updated_by', models.UUIDField(null=True)),
            ],
            options={'db_table': 'price_policies', 'managed': True, 'constraints': [
                models.CheckConstraint(condition=models.Q(margin_bps__gte=0) & models.Q(margin_bps__lte=100000),
                                       name='price_policies_margin_check')]},
        ),
        migrations.RunSQL(GRANTS, migrations.RunSQL.noop),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
