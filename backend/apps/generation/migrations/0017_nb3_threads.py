"""Additive NB3 metadata, with a concurrent partial index and bounded DDL locks."""
from django.db import migrations, models
from django.contrib.postgres.operations import AddIndexConcurrently
from apps.common.indexes import PostgreSQLIndex


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('generation', '0016_generation_price_credit')]
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(
                "BEGIN; SET LOCAL lock_timeout = '5s'; ALTER TABLE generations "
                "ADD COLUMN image_thread_id uuid NULL, ADD COLUMN image_parent_id uuid NULL, "
                "ADD COLUMN interaction_expires_at bigint NULL; COMMIT;",
                "BEGIN; SET LOCAL lock_timeout = '5s'; ALTER TABLE generations "
                "DROP COLUMN interaction_expires_at, DROP COLUMN image_parent_id, DROP COLUMN image_thread_id; COMMIT;")],
            state_operations=[
                migrations.AddField(model_name='generation', name='image_thread_id', field=models.UUIDField(null=True)),
                migrations.AddField(model_name='generation', name='image_parent_id', field=models.UUIDField(null=True)),
                migrations.AddField(model_name='generation', name='interaction_expires_at', field=models.BigIntegerField(null=True)),
            ]),
        AddIndexConcurrently(model_name='generation', index=PostgreSQLIndex(
            fields=['image_thread_id'], condition=models.Q(image_thread_id__isnull=False), name='generations_image_thread_idx')),
    ]
