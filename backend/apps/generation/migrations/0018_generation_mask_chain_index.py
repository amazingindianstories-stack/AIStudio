"""Tagged-mask steps are found by their chain root, built without locking writes."""
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations
from django.db.models.fields.json import KeyTransform

from apps.common.indexes import PostgreSQLIndex


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('generation', '0017_nb3_threads')]
    operations = [
        AddIndexConcurrently(model_name='generation', index=PostgreSQLIndex(
            KeyTransform('rootId', KeyTransform('maskChain', 'submission_input')), name='generations_mask_chain_idx')),
    ]
