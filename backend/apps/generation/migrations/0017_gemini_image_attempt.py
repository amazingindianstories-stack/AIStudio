"""Add a durable NB3 attempt journal; no existing job or ledger state is rewritten."""
from django.contrib.postgres.functions import RandomUUID
from django.db import migrations, models
import django.db.models.deletion

GRANTS = """
ALTER TABLE gemini_image_attempts ENABLE ROW LEVEL SECURITY;
CREATE POLICY gemini_attempt_generation_access ON gemini_image_attempts
    USING (EXISTS (SELECT 1 FROM generations WHERE id=generation_id))
    WITH CHECK (EXISTS (SELECT 1 FROM generations WHERE id=generation_id));
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='goal4_green_preview_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON gemini_image_attempts TO goal4_green_preview_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='goal4_green_preview_api') THEN
        GRANT SELECT, DELETE ON gemini_image_attempts TO goal4_green_preview_api;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='goal4_green_history_writer') THEN
        GRANT SELECT ON gemini_image_attempts TO goal4_green_history_writer;
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [('generation', '0016_generation_price_credit')]
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.CreateModel(
            name='GeminiImageAttempt',
            fields=[
                ('id', models.UUIDField(primary_key=True, db_default=RandomUUID(), serialize=False)),
                ('number', models.PositiveSmallIntegerField()),
                ('owner', models.TextField()),
                ('contract_hash', models.TextField()),
                ('state', models.TextField()),
                ('created_at', models.BigIntegerField()),
                ('deadline_at', models.BigIntegerField()),
                ('retry_at', models.BigIntegerField(null=True)),
                ('response', models.JSONField(null=True)),
                ('generation', models.ForeignKey('generation.generation', on_delete=django.db.models.deletion.CASCADE, db_index=False)),
            ],
            options={'db_table': 'gemini_image_attempts', 'constraints': [
                models.UniqueConstraint(fields=['generation', 'number'], name='gemini_image_attempt_number_key')]},
        ),
        migrations.RunSQL(GRANTS, migrations.RunSQL.noop),
    ]
