"""The test runner (config.settings.test).

A TransactionTestCase empties every table when it ends, including the provider rates migration admin_dashboard 0004
seeds, and Django then sends post_migrate. The launch rates are put back at that point, so every test prices ByteDance
jobs from the same table a migrated database starts with.
"""
import importlib

from django.apps import apps
from django.db import connections
from django.db.models.signals import post_migrate
from django.test.runner import DiscoverRunner


def restore_provider_rates(sender, using='default', **kwargs):
    # A test that migrates back past 0004 has no rate table to fill.
    if sender.label == 'admin_dashboard' and 'provider_rates' in connections[using].introspection.table_names():
        importlib.import_module('apps.admin_dashboard.migrations.0004_provider_rates').seed(apps, None)


class Runner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        post_migrate.connect(restore_provider_rates, dispatch_uid='testsupport.restore_provider_rates')
