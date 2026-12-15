"""Raise MCP connections still at the old $10 default daily cap to the new $3,000 default.

Data only, no schema change: it updates ``daily_cap_cents`` on rows that equal the old default and leaves every
other value (a cap a user chose) alone. The effective cap is still bounded by the user's own agent cap at spend
time. Reverse puts rows at the new default back to the old one.
"""
from django.db import migrations

OLD_DEFAULT = 1000
NEW_DEFAULT = 300000


def _move(apps, schema_editor, source, target):
    apps.get_model('mcp_auth', 'McpToken').objects.filter(daily_cap_cents=source).update(daily_cap_cents=target)


def raise_default(apps, schema_editor):
    _move(apps, schema_editor, OLD_DEFAULT, NEW_DEFAULT)


def restore_default(apps, schema_editor):
    _move(apps, schema_editor, NEW_DEFAULT, OLD_DEFAULT)


class Migration(migrations.Migration):

    dependencies = [('mcp_auth', '0001_initial')]

    operations = [migrations.RunPython(raise_default, restore_default)]
