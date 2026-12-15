"""Raise MCP connections still at the old $10 default daily cap to the new $3,000 default.

Data only, no schema change: it updates ``daily_cap_cents`` on rows that equal the old default and leaves every
other value (a cap a user chose) alone. The effective cap is still bounded by the user's own agent cap at spend
time. Reverse is a no-op: rolling back never lowers a cap, since a row at the new default may be a cap a user chose.
"""
from django.db import migrations

OLD_DEFAULT = 1000
NEW_DEFAULT = 300000


def raise_default(apps, schema_editor):
    apps.get_model('mcp_auth', 'McpToken').objects.filter(daily_cap_cents=OLD_DEFAULT).update(daily_cap_cents=NEW_DEFAULT)


class Migration(migrations.Migration):

    dependencies = [('mcp_auth', '0001_initial')]

    operations = [migrations.RunPython(raise_default, migrations.RunPython.noop)]
