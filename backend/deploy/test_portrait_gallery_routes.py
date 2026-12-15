"""Portrait Gallery routes pass the gateway; the migration count the launchers accept includes 0007."""
import importlib.util
from pathlib import Path

from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import SimpleTestCase, TestCase

spec = importlib.util.spec_from_file_location('veevee_gateway_portraits', Path(__file__).with_name('gateway.py'))
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)
ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'


class PortraitGalleryRouteTests(SimpleTestCase):
    def test_gallery_routes_pass_the_gateway_on_every_method_they_use(self):
        for method, path in (('GET', '/api/portraits'), ('HEAD', '/api/portraits'), ('POST', '/api/portraits'), ('PATCH', f'/api/portraits/{ID}'),
                             ('POST', '/api/portraits/delete'), ('GET', '/api/portraits/references'), ('POST', '/api/portraits/references/retry'),
                             ('GET', '/api/assets/portraits'), ('POST', '/api/assets/portraits/upload')):
            for flags in ((True, True), (False, False)):
                self.assertTrue(gateway.allowed(method, path, *flags), (method, path, flags))

    def test_admin_portrait_settings_stay_reachable_and_gated_admin_routes_do_not(self):
        self.assertTrue(gateway.allowed('POST', '/api/admin/portrait-settings'))
        self.assertFalse(gateway.allowed('POST', '/api/admin/audit/runtime'))

    def test_launchers_accept_the_migration_counts_before_and_after_each_portrait_migration(self):
        from deploy import legacy_config
        self.assertEqual(legacy_config.MIGRATION_ROWS, (60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100, 101, 102, 103, 104, 105, 106, 107, 108, 109))


class AppliedMigrationRowsTests(TestCase):
    def test_the_launchers_accept_production_once_every_migration_is_applied(self):
        """Production held 60 rows when the graph was its 26 baseline files (docs/operations/status.md P0.2, P1.1); each later
        migration adds one row."""
        from deploy import legacy_config
        self.assertEqual(max(legacy_config.MIGRATION_ROWS), 60 + MigrationRecorder(connection).migration_qs.count() - 26)
