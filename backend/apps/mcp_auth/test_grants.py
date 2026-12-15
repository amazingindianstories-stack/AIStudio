"""Production has no default privileges, so every new table must grant the runtime roles itself."""
import uuid

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from apps.mcp_auth import policy

TABLES = ['mcp_clients', 'mcp_rate_windows', 'mcp_auth_codes', 'mcp_tokens', 'canvas_board_ai_jobs']
ROLES = ['goal4_green_preview_api', 'goal4_green_preview_worker']
HISTORY_ROLE = 'goal4_green_history_writer'


class NewTableGrantTests(TransactionTestCase):
    def test_runtime_roles_can_use_the_agent_access_and_board_job_tables(self):
        executor = MigrationExecutor(connection)
        final = executor.loader.graph.leaf_nodes()
        previous = [node for node in final if node[0] not in ('mcp_auth', 'canvas')] + [('canvas', '0005_boardactivity'), ('mcp_auth', None)]
        self.assert_granted(previous, final, TABLES)

    def test_runtime_roles_can_use_the_rate_price_and_cost_record_tables(self):
        executor = MigrationExecutor(connection)
        final = executor.loader.graph.leaf_nodes()
        previous = [node for node in final if node[0] not in ('admin_dashboard', 'generation')] + [
            ('admin_dashboard', '0003_railway_v2_pricing'), ('generation', '0014_generation_media_missing_at')]
        self.assert_granted(previous, final, ['provider_rates', 'price_policies', 'deleted_generation_costs', 'generation_cost_adjustments'])

    def assert_granted(self, previous, final, tables):
        executor = MigrationExecutor(connection)
        created = []
        try:
            executor.migrate(previous)
            with connection.cursor() as cursor:
                for role in ROLES + [HISTORY_ROLE]:
                    cursor.execute(f'CREATE ROLE {role} NOLOGIN')
                    created.append(role)
            MigrationExecutor(connection).migrate(final)
            with connection.cursor() as cursor:
                for role in ROLES:
                    for table in tables:
                        for privilege in ('SELECT', 'INSERT', 'UPDATE', 'DELETE'):
                            cursor.execute('SELECT has_table_privilege(%s, %s, %s)', [role, table, privilege])
                            self.assertTrue(cursor.fetchone()[0], f'{role} lacks {privilege} on {table}')
                for table in tables:
                    cursor.execute('SELECT has_table_privilege(%s, %s, %s), has_table_privilege(%s, %s, %s)',
                                   [HISTORY_ROLE, table, 'SELECT', HISTORY_ROLE, table, 'INSERT'])
                    self.assertEqual(cursor.fetchone(), (True, False), table)
        finally:
            MigrationExecutor(connection).migrate(final)
            with connection.cursor() as cursor:
                for role in created:
                    cursor.execute(f'DROP OWNED BY {role}')
                    cursor.execute(f'DROP ROLE {role}')


class DailyCapMigrationTests(TransactionTestCase):
    """0002 raises connections still at the old $10 default to the new default, leaves chosen caps, and never lowers a cap on reverse."""
    BEFORE = [('mcp_auth', '0001_initial')]

    def caps(self):
        with connection.cursor() as cursor:
            cursor.execute('SELECT name, daily_cap_cents FROM mcp_tokens ORDER BY name')
            return dict(cursor.fetchall())

    def test_old_default_rows_are_raised_custom_rows_untouched_and_reverse_leaves_caps(self):
        final = MigrationExecutor(connection).loader.graph.leaf_nodes()
        try:
            MigrationExecutor(connection).migrate(self.BEFORE)
            apps = MigrationExecutor(connection).loader.project_state(self.BEFORE).apps
            user_model = apps.get_model('authentication', 'User')
            user = user_model.objects.create(email='cap-migration@example.test', password_hash='x', password_salt='x', created_at=1, name='Cap')
            token = apps.get_model('mcp_auth', 'McpToken')
            for name, cap in [('old-default', 1000), ('custom-low', 500), ('custom-high', 5000), ('already-new', 300000)]:
                token.objects.create(user_id=user.id, kind='pat', name=name, token_hash=name, hint=name, scopes=[], resource='r',
                                     auth_version_at_issue=0, daily_cap_cents=cap, auto_approve_cents=0, family_id=uuid.uuid4(),
                                     created_at=1, expires_at=2)
            MigrationExecutor(connection).migrate(final)
            self.assertEqual(self.caps(), {'old-default': policy.TOKEN_DAILY_CAP_DEFAULT, 'custom-low': 500, 'custom-high': 5000,
                                           'already-new': 300000})
            MigrationExecutor(connection).migrate(self.BEFORE)
            self.assertEqual(self.caps(), {'old-default': 300000, 'custom-low': 500, 'custom-high': 5000, 'already-new': 300000})
        finally:
            MigrationExecutor(connection).migrate(final)
