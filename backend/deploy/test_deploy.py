"""Entrypoint credential materialization and gateway route allowlist."""
import contextlib
import importlib.util
import io
import os
import stat
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlsplit
from django.test import SimpleTestCase
from deploy import entrypoint

spec = importlib.util.spec_from_file_location('veevee_gateway', Path(__file__).with_name('gateway.py'))
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)


class EntrypointTests(SimpleTestCase):
    def test_credentials_are_private_files_and_tls_is_verified(self):
        env = entrypoint.prepare_environment({
            'DATABASE_URL': 'postgresql://role:pw@db.internal:5432/railway',
            'VEEVEE_DATABASE_CA_PEM': '-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n',
            'GCP_ADC_JSON': '{"type": "service_account", "client_email": "x@example.invalid"}',
        })
        self.assertNotIn('VEEVEE_DATABASE_CA_PEM', env)
        self.assertNotIn('GCP_ADC_JSON', env)
        query = dict(parse_qsl(urlsplit(env['DATABASE_URL']).query))
        self.assertEqual(query['sslmode'], 'verify-full')
        for path in (query['sslrootcert'], env['GOOGLE_APPLICATION_CREDENTIALS']):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(query['sslrootcert'])).st_mode), 0o700)
        self.assertEqual(env['DJANGO_SETTINGS_MODULE'], 'config.settings.production')

    def test_a_pooled_connection_encrypts_to_the_pooler_and_leaves_database_verification_to_it(self):
        env = entrypoint.prepare_environment({
            'DATABASE_URL': 'postgresql://role:pw@pgbouncer.railway.internal:6432/veevee_api', 'VEEVEE_DB_POOLED': '1',
            'VEEVEE_DATABASE_CA_PEM': '-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n'})
        query = dict(parse_qsl(urlsplit(env['DATABASE_URL']).query))
        self.assertEqual(query, {'sslmode': 'require'})
        self.assertNotIn('VEEVEE_DATABASE_CA_PEM', env)

    def test_malformed_credentials_and_weak_ingress_fail_fast(self):
        with self.assertRaises(ValueError):
            entrypoint.prepare_environment({'DATABASE_URL': 'postgresql://a@b/c', 'GCP_ADC_JSON': 'not json'})
        with self.assertRaises(SystemExit):
            entrypoint.run_api({'VEEVEE_INGRESS_SECRET': 'short'})
        with self.assertRaises(SystemExit):
            entrypoint.main(['entrypoint', 'shell'])


class AgentWorkerDeployTests(SimpleTestCase):
    def run_worker(self, env):
        from unittest.mock import patch
        with patch.dict(os.environ, {}, clear=True), patch('django.setup'), \
                patch('django.core.management.execute_from_command_line') as execute:
            entrypoint.run_worker('agent', env)
        return execute.call_args.args[0]

    def test_agent_component_runs_the_agent_worker_with_validated_slots(self):
        self.assertEqual(entrypoint.WORKER_COMMANDS['agent'], ['agent_worker', '--interval', '1'])
        for override, expected in ((None, '4'), ('1', '1'), ('8', '8')):
            env = {} if override is None else {'VEEVEE_AGENT_WORKER_SLOTS': override}
            with self.subTest(override=override):
                self.assertEqual(self.run_worker(env), ['manage.py', 'agent_worker', '--interval', '1', '--concurrency', expected])
        # The generation worker's own setting never sizes the agent worker.
        self.assertEqual(self.run_worker({'VEEVEE_GENERATION_WORKER_SLOTS': '7'})[-1], '4')
        for override in ('', 'no', '0', '9', '2.5'):
            with self.subTest(override=override), self.assertRaisesRegex(SystemExit, 'VEEVEE_AGENT_WORKER_SLOTS must be an integer from 1 to 8'):
                entrypoint.agent_worker_slots({'VEEVEE_AGENT_WORKER_SLOTS': override})

    def test_main_dispatches_the_agent_component_to_its_worker(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {'DATABASE_URL': 'fixture'}, clear=True), \
                patch.object(entrypoint, 'prepare_environment', side_effect=lambda env: dict(env)), \
                patch.object(entrypoint, 'run_worker', return_value=0) as worker, patch.object(entrypoint, 'run_api') as api:
            self.assertEqual(entrypoint.main(['entrypoint', 'agent']), 0)
        self.assertEqual(worker.call_args.args, ('agent', {'DATABASE_URL': 'fixture', 'VEEVEE_RUNTIME_COMPONENT': 'agent'}))
        api.assert_not_called()

    def test_the_agent_component_needs_a_quote_secret(self):
        import subprocess
        import sys
        backend = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        def settings_error(**env):
            done = subprocess.run([sys.executable, '-c', 'import config.settings.base'], capture_output=True, text=True,
                                  env=dict(os.environ, **env), cwd=backend, timeout=120)
            return done.stderr if done.returncode else None
        self.assertIn('The agent component needs a 32+ character MCP_QUOTE_SECRET',
                      settings_error(VEEVEE_RUNTIME_COMPONENT='agent', MCP_QUOTE_SECRET='short') or '')
        self.assertIsNone(settings_error(VEEVEE_RUNTIME_COMPONENT='agent', MCP_QUOTE_SECRET='q' * 32))


class GatewayAllowlistTests(SimpleTestCase):
    def test_routes(self):
        allowed = lambda method, path: gateway.allowed(method, path, True, True)  # noqa: E731
        for method, path in (('POST', '/api/generate/image'), ('POST', '/api/generate/video'), ('POST', '/api/generate/video/finalize'),
                             ('POST', '/api/generate/depth'), ('GET', '/api/generate/depth/status'), ('POST', '/api/worker/depth/claim'),
                             ('POST', '/api/worker/depth/complete'), ('GET', '/api/history'), ('GET', '/api/worker/depth/status')):
            self.assertTrue(allowed(method, path), (method, path))
        for method, path in (('POST', '/api/generate/upscale'), ('POST', '/api/queue/execute'), ('POST', '/api/worker/other'),
                             ('GET', '/api/worker/depth/claim'), ('POST', '/api/webhooks/x'), ('GET', '/healthz')):
            self.assertFalse(allowed(method, path), (method, path))
        self.assertFalse(gateway.allowed('POST', '/api/generate/video', False, True))
        for method in ('GET', 'POST'):
            self.assertTrue(allowed(method, '/api/admin/portrait-settings'), method)
        self.assertTrue(allowed('GET', '/api/portraits/managed'))
        self.assertTrue(allowed('DELETE', '/api/portraits/managed/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'))
        self.assertTrue(allowed('POST', '/api/admin/users'))
        self.assertFalse(allowed('POST', '/api/admin/audit/runtime'))

    def test_magnific_upscale_route_needs_paid_routes_and_its_flag(self):
        self.assertFalse(gateway.allowed('POST', '/api/generate/upscale', True, True))
        self.assertFalse(gateway.allowed('POST', '/api/generate/upscale', True, True, False))
        self.assertFalse(gateway.allowed('POST', '/api/generate/upscale', False, True, True))
        self.assertTrue(gateway.allowed('POST', '/api/generate/upscale', True, True, True))
        for method, path in (('GET', '/api/generate/upscale/status'), ('PUT', '/api/generate/upscale'), ('POST', '/api/generate/upscale/x'),
                             ('POST', '/api/queue/execute')):
            self.assertFalse(gateway.allowed(method, path, True, True, True), (method, path))
        # Everything allowed before stays allowed; nothing else opens with the flag.
        for method, path in (('POST', '/api/generate/image'), ('POST', '/api/generate/video'), ('GET', '/api/history'),
                             ('POST', '/api/admin/users'), ('POST', '/api/worker/other')):
            self.assertEqual(gateway.allowed(method, path, True, True, True), gateway.allowed(method, path, True, True), (method, path))

    def test_entrypoint_passes_the_flag_to_the_gateway(self):
        import json
        from unittest.mock import patch
        captured = {}

        class Child:
            def __init__(self, args, **kwargs):
                self.stdin, self.returncode = self, 0
            def write(self, data):
                captured['config'] = json.loads(data)
            def close(self):
                pass
            def poll(self):
                return 0
            def wait(self):
                return 0
            def terminate(self):
                pass
        for value, expected in (('1', True), (None, False)):
            env = {'VEEVEE_INGRESS_SECRET': 's' * 64, 'PORT': '18081', 'VEEVEE_PAID_GUARD': '{}'}
            if value:
                env['VEEVEE_MAGNIFIC_UPSCALE'] = value
            with patch('subprocess.Popen', Child), patch('signal.signal'):
                entrypoint.run_api(env)
            self.assertIs(captured['config']['magnific_upscale'], expected)

    def test_the_client_address_key_is_derived_and_shared_by_the_gateway_and_gunicorn(self):
        import hashlib
        import hmac
        import json
        from unittest.mock import patch
        launched = []

        class Child:
            def __init__(self, args, **kwargs):
                self.stdin, self.returncode, self.env = self, 0, kwargs.get('env')
                launched.append(self)
            def write(self, data):
                self.config = json.loads(data)
            def close(self):
                pass
            def poll(self):
                return 0
            def wait(self):
                return 0
            def terminate(self):
                pass
        secret = 's' * 64
        with patch('subprocess.Popen', Child), patch('signal.signal'):
            entrypoint.run_api({'VEEVEE_INGRESS_SECRET': secret, 'PORT': '18081', 'VEEVEE_PAID_GUARD': '{}'})
        server, gate = launched
        expected = hmac.new(secret.encode(), b'veevee-client-address-v1', hashlib.sha256).hexdigest()
        self.assertEqual(entrypoint.client_address_key(secret), expected)
        self.assertEqual(gate.config['client_address_key'], expected)
        self.assertEqual(server.env['VEEVEE_CLIENT_ADDRESS_KEY'], expected)
        self.assertNotEqual(expected, secret)
        self.assertNotIn(secret, json.dumps(server.env))
        self.assertNotEqual(entrypoint.client_address_key('t' * 64), expected)


class McpServiceDeployTests(SimpleTestCase):
    def capture(self, env):
        import json
        from unittest.mock import patch
        launched = []

        class Child:
            def __init__(self, args, **kwargs):
                self.stdin, self.returncode, self.args, self.env = self, 0, args, kwargs.get('env')
                launched.append(self)
            def write(self, data):
                self.config = json.loads(data)
            def close(self):
                pass
            def poll(self):
                return 0
            def wait(self):
                return 0
            def terminate(self):
                pass
        with patch('subprocess.Popen', Child), patch('signal.signal'):
            entrypoint.run_mcp(env)
        return launched

    def test_mcp_runs_uvicorn_on_loopback_behind_the_gateway_in_mcp_mode(self):
        server, gate = self.capture({'VEEVEE_MCP': '1', 'VEEVEE_INGRESS_SECRET': 's' * 64, 'PORT': '8080', 'PATH': '/usr/bin'})
        self.assertEqual(server.args[1:4], ['-m', 'uvicorn', 'apps.mcp.asgi:application'])
        self.assertEqual(server.args[server.args.index('--port') + 1], '18082')
        self.assertEqual(server.args[server.args.index('--host') + 1], '127.0.0.1')
        self.assertEqual(server.args[server.args.index('--workers') + 1], '1')
        self.assertNotIn('VEEVEE_INGRESS_SECRET', server.env)
        self.assertEqual(gate.config, {'secret': 's' * 64, 'port': 8080, 'mode': 'mcp'})
        self.assertEqual(gate.env, {'PATH': '/usr/bin'})

    def test_mcp_needs_its_switch_and_a_strong_ingress_secret(self):
        with self.assertRaises(SystemExit):
            entrypoint.run_mcp({'VEEVEE_INGRESS_SECRET': 's' * 64})
        with self.assertRaises(SystemExit):
            entrypoint.run_mcp({'VEEVEE_MCP': '1', 'VEEVEE_INGRESS_SECRET': 'short'})

    def test_gateway_mcp_mode_passes_only_the_mcp_endpoint(self):
        for method, path, expected in (('POST', '/mcp', True), ('GET', '/mcp', True), ('DELETE', '/mcp', True),
                                       ('PUT', '/mcp', False), ('POST', '/mcp/', False), ('POST', '/api/history', False),
                                       ('GET', '/api/health', False), ('POST', '/api/generate/image', False), ('GET', '/healthz', False)):
            self.assertIs(gateway.allowed_mcp(method, path), expected, (method, path))
        self.assertEqual(gateway.upstream_wait('POST', '/mcp', 'mcp'), 55)
        self.assertEqual(gateway.upstream_wait('GET', '/mcp', 'mcp'), 25)
        self.assertEqual(gateway.upstream_wait('POST', '/mcp'), 25)
        self.assertEqual(gateway.UPSTREAMS['mcp'], (entrypoint.MCP_PORT, '/healthz'))
        for port in (18080, 18082):
            with self.assertRaises(ValueError):
                gateway.serve('s' * 64, port, mode='mcp')
        with self.assertRaises(ValueError):
            gateway.serve('s' * 64, 18081, mode='other')


class LegacyConfigTests(SimpleTestCase):
    """The versioned image reads the Green services' existing configuration unchanged."""
    CA = b'-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n'

    def setUp(self):
        import base64
        import hashlib
        from unittest.mock import patch
        from deploy import legacy_config
        self.legacy = legacy_config
        patcher = patch.object(legacy_config, 'CA_SHA256', hashlib.sha256(self.CA).hexdigest())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.base = {'database': 'railway', 'database_password': 'p@ss/word', 'ca_base64': base64.b64encode(self.CA).decode(),
                     'adc': {'type': 'service_account', 'client_email': 'svc@example.invalid'}, 'django_secret': 'd' * 64,
                     'auth_secret': 'a' * 64, 'media_prefix': 'private/prefix/value/'}
        self.paid = {'configuration': {'approved_scope': 'SCOPE', 'unlimited_new_jobs': True, 'maximum_total_cents': None,
                                       'authorization': {'kind': 'x'}},
                     'provider_environment': {'ARK_API_KEY': 'ark', 'GOOGLE_API_KEY': 'google', 'SEEDANCE_MODEL': 'm'},
                     'guard_base64': 'ignored'}

    def api_env(self, **cfg):
        import json
        config = {**self.base, 'role': 'goal4_green_preview_api', 'ingress_secret': 'i' * 64, 'paid': self.paid,
                  'new_exports': {'scope': 'x'}, **cfg}
        return {'GOAL4_PREVIEW_CONFIGURATION': json.dumps(config), 'GOAL4_PREVIEW_BROWSER_ORIGINS': 'https://veevee.ai',
                'GOAL4_PREVIEW_APP_ORIGIN': 'https://old-preview.example', 'PATH': '/usr/bin', 'RAILWAY_DEPLOYMENT_ID': 'dep', 'PORT': '8080',
                'GOAL4_PREVIEW_LAUNCHER': 'code-that-must-not-reach-django',
                'GOAL4_PREVIEW_PORTRAIT_CONFIGURATION': json.dumps({'read_environment': {'BYTEPLUS_ACCESS_KEY_ID': 'k', 'BYTEPLUS_SECRET_ACCESS_KEY': 's'}})}

    def worker_env(self, kind, **cfg):
        import json
        config = {**self.base, 'kind': kind, 'role': 'goal4_green_preview_worker', 'historical_replay_authorized': False,
                  'paid_providers_authorized': kind != 'export', 'browser_origin': 'https://veevee.ai',
                  'lease_prefix': 'lease:g4preview:x:', 'naming_prefix': 'g4preview:y:', 'provider_media_hosts': ['cdn.example'],
                  'rls_tables': ['generations'], 'hidden_job_contracts': {'generations': ['id']}, **cfg}
        if kind != 'export':
            config.setdefault('paid', self.paid)
        else:
            config.setdefault('new_exports', {'scope': 'x'})
        return {'GOAL4_PREVIEW_WORKER_CONFIGURATION': json.dumps(config), 'GOAL4_PREVIEW_WORKER_LAUNCHER': 'code', 'PATH': '/usr/bin'}

    def test_api_mapping_matches_the_old_launcher(self):
        import json
        env = self.api_env()
        self.assertTrue(self.legacy.present(env))
        out = self.legacy.translate('api', env)
        self.assertEqual(out['DATABASE_URL'], 'postgresql://goal4_green_preview_api:p%40ss%2Fword@green-postgres18.railway.internal:5432/railway')
        self.assertEqual((out['PUBLIC_APP_URL'], out['DJANGO_BROWSER_ORIGINS'], out['PORT']), ('https://old-preview.example', 'https://veevee.ai', '18081'))
        self.assertEqual((out['MOCK_GENERATION'], out['MOCK_ASSET_PROVIDER'], out['ARK_API_KEY']), ('0', '0', 'ark'))
        self.assertEqual(json.loads(out['VEEVEE_PAID_GUARD']), {'approved_scope': 'SCOPE', 'unlimited_new_jobs': True, 'maximum_total_cents': None})
        self.assertEqual((out['VEEVEE_EXPORT_ADMISSION'], out['VEEVEE_PORTRAIT_LIFECYCLE'], out['BYTEPLUS_ACCESS_KEY_ID']), ('1', '1', 'k'))
        self.assertEqual(out['VEEVEE_INGRESS_SECRET'], 'i' * 64)
        self.assertEqual(out['RAILWAY_DEPLOYMENT_ID'], 'dep')
        self.assertFalse(any(key.startswith('GOAL4_') for key in out), 'launcher code and blobs never reach Django')
        self.assertNotIn('VEEVEE_LEASE_PREFIX', out)
        prepared = entrypoint.prepare_environment(out)
        self.assertIn('sslmode=verify-full', prepared['DATABASE_URL'])
        override = self.legacy.translate('api', {**env, 'VEEVEE_PUBLIC_APP_URL_OVERRIDE': 'https://veevee.ai'})
        self.assertEqual(override['PUBLIC_APP_URL'], 'https://veevee.ai')
        self.assertNotIn('VEEVEE_PUBLIC_APP_URL_OVERRIDE', override)
        self.assertFalse(self.legacy.present({**env, 'DATABASE_URL': 'postgresql://explicit'}))

    def test_the_pooler_variable_points_every_component_at_its_own_alias_and_unset_means_direct(self):
        from urllib.parse import urlsplit
        pooler = 'pgbouncer.railway.internal:6432'
        for component, env in (('api', self.api_env()), ('mcp', {**self.api_env(), 'VEEVEE_MCP': '1'}), ('agent', self.api_env()),
                               ('generation', self.worker_env('generation')), ('export', self.worker_env('export'))):
            with self.subTest(component=component):
                direct = self.legacy.translate(component, env)
                self.assertNotIn('VEEVEE_DB_POOLED', direct)
                self.assertEqual(urlsplit(direct['DATABASE_URL']).hostname, 'green-postgres18.railway.internal')
                out = self.legacy.translate(component, {**env, 'VEEVEE_DB_POOLER': pooler})
                url = urlsplit(out['DATABASE_URL'])
                self.assertEqual((url.hostname, url.port, url.path, out['VEEVEE_DB_POOLED']),
                                 ('pgbouncer.railway.internal', 6432, f'/veevee_{component}', '1'))
                self.assertEqual((url.username, url.password), (urlsplit(direct['DATABASE_URL']).username, 'p%40ss%2Fword'))
                self.assertEqual({k: v for k, v in out.items() if k not in ('DATABASE_URL', 'VEEVEE_DB_POOLED')},
                                 {k: v for k, v in direct.items() if k != 'DATABASE_URL'})

    def test_the_pooler_must_be_a_private_network_host(self):
        for pooler in ('pgbouncer.example.com:6432', 'pgbouncer.railway.internal', 'x@evil.railway.internal:6432',
                       'pgbouncer.railway.internal:6432/other', 'localhost:6432'):
            with self.subTest(pooler=pooler), self.assertRaises(SystemExit):
                self.legacy.translate('api', {**self.api_env(), 'VEEVEE_DB_POOLER': pooler})

    def media_s3_components(self):
        return (('api', self.api_env()), ('mcp', {**self.api_env(), 'VEEVEE_MCP': '1'}), ('agent', self.api_env()),
                ('generation', self.worker_env('generation')), ('export', self.worker_env('export')),
                ('scheduler', self.worker_env('scheduler')))

    def test_the_media_s3_switch_moves_every_service_to_the_bucket_and_unset_means_gcs(self):
        s3 = {'VEEVEE_MEDIA_S3': 'primary', 'VEEVEE_MEDIA_S3_BUCKET': 'ais-film-platform-media',
              'AWS_ACCESS_KEY_ID': 'AKIAFIXTURE', 'AWS_SECRET_ACCESS_KEY': 'fixture-secret'}
        added = {'VEEVEE_MEDIA_BACKEND': 's3', 'AWS_S3_BUCKET_NAME': 'ais-film-platform-media', 'AWS_REGION': 'us-east-1',
                 'AWS_ACCESS_KEY_ID': 'AKIAFIXTURE', 'AWS_SECRET_ACCESS_KEY': 'fixture-secret'}
        for component, env in self.media_s3_components():
            with self.subTest(component=component):
                gcs = self.legacy.translate(component, env)
                self.assertEqual((gcs['VEEVEE_MEDIA_BACKEND'], gcs['GCP_MEDIA_BUCKET']), ('gcs', 'aistudio-media-bucket'))
                self.assertFalse(any(key.startswith('AWS_') and key != 'AWS_EC2_METADATA_DISABLED' for key in gcs))
                self.assertNotIn('GCS_MIGRATION_READ_FALLBACK', gcs)
                # A key pair left on the service after the switch is unset stays out of Django: unsetting is the rollback.
                self.assertEqual(self.legacy.translate(component, {**env, **s3, 'VEEVEE_MEDIA_S3': ''}), gcs)
                out = self.legacy.translate(component, {**env, **s3})
                self.assertEqual(out, {**gcs, **added}, 'only the media backend and its credentials change')
                self.assertEqual(out['VEEVEE_MEDIA_PREFIX'], 'private/prefix/value/', 'writes keep the GCS object names')
                fallback = self.legacy.translate(component, {**env, **s3, 'VEEVEE_MEDIA_S3': 'fallback',
                                                             'VEEVEE_MEDIA_S3_REGION': 'us-east-1'})
                self.assertEqual(fallback, {**gcs, **added, 'VEEVEE_MEDIA_BACKEND': 'gcs', 'GCS_MIGRATION_READ_FALLBACK': '1'})

    def test_the_media_copy_runs_on_the_service_credentials_and_leaves_no_credential_file(self):
        from deploy import media_copy
        s3 = {'VEEVEE_MEDIA_S3': 'primary', 'VEEVEE_MEDIA_S3_BUCKET': 'ais-film-platform-media',
              'AWS_ACCESS_KEY_ID': 'AKIAFIXTURE', 'AWS_SECRET_ACCESS_KEY': 'fixture-secret'}
        with mock.patch.dict(os.environ, {**self.worker_env('generation'), **s3}, clear=True):
            env, directory = media_copy.build_environment(dict(os.environ))
        try:
            self.assertEqual((env['AWS_S3_BUCKET_NAME'], env['GCP_MEDIA_BUCKET']), ('ais-film-platform-media', 'aistudio-media-bucket'))
            self.assertEqual(stat.S_IMODE(os.stat(env['GOOGLE_APPLICATION_CREDENTIALS']).st_mode), 0o600)
            self.assertNotIn('GCP_ADC_JSON', env)
        finally:
            import shutil
            shutil.rmtree(directory)

    def test_the_media_s3_switch_refuses_to_start_half_configured(self):
        s3 = {'VEEVEE_MEDIA_S3': 'primary', 'VEEVEE_MEDIA_S3_BUCKET': 'ais-film-platform-media',
              'AWS_ACCESS_KEY_ID': 'AKIAFIXTURE', 'AWS_SECRET_ACCESS_KEY': 'fixture-secret'}
        for change in ({'VEEVEE_MEDIA_S3': 'yes'}, {'VEEVEE_MEDIA_S3_BUCKET': ''}, {'VEEVEE_MEDIA_S3_BUCKET': 'Bad_Bucket'},
                       {'VEEVEE_MEDIA_S3_REGION': 'nowhere'}, {'AWS_ACCESS_KEY_ID': ''}, {'AWS_SECRET_ACCESS_KEY': ''}):
            with self.subTest(change=change), self.assertRaises(SystemExit):
                self.legacy.translate('api', {**self.api_env(), **s3, **change})
        unprefixed = self.api_env(media_prefix='')
        with self.assertRaises(SystemExit):
            self.legacy.translate('api', {**unprefixed, **s3})

    def test_magnific_key_flag_and_cdn_pass_through_only_when_set(self):
        plain = self.legacy.translate('generation', {**self.worker_env('generation'), 'MAGNIFIC_API_KEY': 'mk'})
        self.assertNotIn('MAGNIFIC_API_KEY', plain, 'a key set ahead of the flag stays out of Django')
        self.assertNotIn('VEEVEE_MAGNIFIC_UPSCALE', plain)
        self.assertEqual(plain['VEEVEE_PROVIDER_MEDIA_HOSTS'], 'cdn.example')
        enabled = self.legacy.translate('generation', {**self.worker_env('generation'), 'MAGNIFIC_API_KEY': 'mk', 'VEEVEE_MAGNIFIC_UPSCALE': '1'})
        self.assertEqual((enabled['MAGNIFIC_API_KEY'], enabled['VEEVEE_MAGNIFIC_UPSCALE']), ('mk', '1'))
        self.assertEqual(enabled['VEEVEE_PROVIDER_MEDIA_HOSTS'], 'cdn.example,cdn-magnific.freepik.com,ai-statics.magnific.com')
        api = self.legacy.translate('api', {**self.api_env(), 'MAGNIFIC_API_KEY': 'mk', 'VEEVEE_MAGNIFIC_UPSCALE': '1'})
        self.assertEqual((api['MAGNIFIC_API_KEY'], api['VEEVEE_MAGNIFIC_UPSCALE']), ('mk', '1'))

    def test_gemini_omni_switch_passes_through_only_when_set(self):
        for component, env in (('generation', self.worker_env('generation')), ('api', self.api_env())):
            self.assertNotIn('VEEVEE_GEMINI_OMNI', self.legacy.translate(component, env))
            self.assertEqual(self.legacy.translate(component, {**env, 'VEEVEE_GEMINI_OMNI': '1'})['VEEVEE_GEMINI_OMNI'], '1')

    def test_vertex_paid_services_do_not_require_or_expose_the_retired_gemini_key(self):
        import copy
        old = self.paid
        self.paid = copy.deepcopy(old)
        self.addCleanup(lambda: setattr(self, 'paid', old))
        self.paid['provider_environment'].pop('GOOGLE_API_KEY')
        for component, env in (('api', self.api_env()), ('generation', self.worker_env('generation')),
                               ('scheduler', self.worker_env('scheduler')), ('agent', self.api_env())):
            with self.subTest(component=component):
                translated = self.legacy.translate(component, {**env, 'GOOGLE_GENAI_BACKEND': 'vertex'})
                self.assertEqual(translated['GOOGLE_GENAI_BACKEND'], 'vertex')
                self.assertNotIn('GOOGLE_API_KEY', translated)
                with self.assertRaisesRegex(SystemExit, 'provider environment'):
                    self.legacy.translate(component, {**env, 'GOOGLE_GENAI_BACKEND': 'gemini'})

    def test_omnihuman_reuses_the_byteplus_pair_on_the_enabled_generation_worker_only(self):
        import json
        portrait = {'GOAL4_PREVIEW_PORTRAIT_CONFIGURATION': json.dumps({'read_environment': {
            'BYTEPLUS_ACCESS_KEY_ID': 'k', 'BYTEPLUS_SECRET_ACCESS_KEY': 's', 'BYTEPLUS_ARK_REGION': 'ap-southeast-1'}})}
        pair = {'BYTEPLUS_ACCESS_KEY_ID', 'BYTEPLUS_SECRET_ACCESS_KEY'}
        for kind in ('generation', 'export', 'scheduler'):
            env = {**self.worker_env(kind), **portrait, 'OMNIHUMAN_ACCESS_KEY_ID': 'a', 'OMNIHUMAN_SECRET_ACCESS_KEY': 'b'}
            off = self.legacy.translate(kind, env)
            self.assertFalse(pair & set(off), 'the pair stays out of a worker without the switch')
            on = self.legacy.translate(kind, {**env, 'VEEVEE_OMNIHUMAN': '1'})
            self.assertEqual(on['VEEVEE_OMNIHUMAN'], '1')
            self.assertFalse({key for key in on if key.startswith('OMNIHUMAN_') or key.startswith('GOAL4_')})
            self.assertEqual({key: on[key] for key in pair if key in on}, {'BYTEPLUS_ACCESS_KEY_ID': 'k', 'BYTEPLUS_SECRET_ACCESS_KEY': 's'}
                             if kind == 'generation' else {}, kind)
            self.assertNotIn('BYTEPLUS_ARK_REGION', on)
        with self.assertRaises(SystemExit):
            self.legacy.translate('generation', {**self.worker_env('generation'), 'VEEVEE_OMNIHUMAN': '1'})
        for reads in ({'BYTEPLUS_ACCESS_KEY_ID': 'k'}, {'BYTEPLUS_ACCESS_KEY_ID': 'k', 'BYTEPLUS_SECRET_ACCESS_KEY': 's', 'ARK_API_KEY': 'x'}):
            with self.subTest(reads=reads), self.assertRaises(SystemExit):
                self.legacy.translate('generation', {**self.worker_env('generation'), 'VEEVEE_OMNIHUMAN': '1',
                    'GOAL4_PREVIEW_PORTRAIT_CONFIGURATION': json.dumps({'read_environment': reads})})
        api = self.legacy.translate('api', {**self.api_env(), 'VEEVEE_OMNIHUMAN': '1'})
        self.assertEqual(api['VEEVEE_OMNIHUMAN'], '1')

    def test_omnihuman_result_host_only_on_the_enabled_generation_worker(self):
        import json
        import socket
        from apps.integrations.remote import UnsafeMediaURL, validated_target
        portrait = {'GOAL4_PREVIEW_PORTRAIT_CONFIGURATION': json.dumps({'read_environment': {'BYTEPLUS_ACCESS_KEY_ID': 'k', 'BYTEPLUS_SECRET_ACCESS_KEY': 's'}})}
        for kind in ('generation', 'export', 'scheduler'):
            off = self.legacy.translate(kind, {**self.worker_env(kind), **portrait})
            on = self.legacy.translate(kind, {**self.worker_env(kind), **portrait, 'VEEVEE_OMNIHUMAN': '1'})
            self.assertEqual(on['VEEVEE_PROVIDER_MEDIA_HOSTS'], 'cdn.example,v16m-default.tiktokcdn.com' if kind == 'generation'
                             else off['VEEVEE_PROVIDER_MEDIA_HOSTS'], kind)
        both = self.legacy.translate('generation', {**self.worker_env('generation'), **portrait, 'VEEVEE_OMNIHUMAN': '1', 'VEEVEE_KLING': '1'})
        self.assertEqual(both['VEEVEE_PROVIDER_MEDIA_HOSTS'], 'cdn.example,h1.inkwai.com,cdn.klingai.com,v16m-default.tiktokcdn.com')
        public = lambda host, port, type=None: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443))]
        hosts = both['VEEVEE_PROVIDER_MEDIA_HOSTS'].split(',')
        url = 'https://v16m-default.tiktokcdn.com/0a1b2c/68f0/video/tos/alisg/tos-alisg-ve-0051c001-sg/o/?a=4475&x-expires=1761500000'
        self.assertEqual(validated_target(url, hosts, public)[0], 'v16m-default.tiktokcdn.com')
        for url in ('https://v16-default.tiktokcdn.com/x.mp4', 'https://evil.tiktokcdn.com/x.mp4', 'http://v16m-default.tiktokcdn.com/x.mp4'):
            with self.subTest(url=url), self.assertRaises(UnsafeMediaURL):
                validated_target(url, hosts, public)

    def test_kling_switch_key_host_and_result_hosts(self):
        kling = {'KLING_API': 'kk', 'KLING_API_HOST': 'https://api.klingai.com'}
        envs = {'api': self.api_env(), **{kind: self.worker_env(kind) for kind in ('generation', 'export', 'scheduler')}}
        for component, env in envs.items():
            off = self.legacy.translate(component, {**env, **kling})
            self.assertFalse({'VEEVEE_KLING', 'KLING_API', 'KLING_API_HOST'} & set(off), 'a key set ahead of the flag stays out of Django')
            self.assertNotIn('h1.inkwai.com', off.get('VEEVEE_PROVIDER_MEDIA_HOSTS', ''))
            on = self.legacy.translate(component, {**env, **kling, 'VEEVEE_KLING': '1'})
            self.assertEqual(on['VEEVEE_KLING'], '1', component)
            # Only the generation worker calls Kling; the API quotes the same host but never holds the key.
            self.assertEqual(on.get('KLING_API'), 'kk' if component == 'generation' else None, component)
            self.assertEqual(on.get('KLING_API_HOST'), 'https://api.klingai.com' if component in ('api', 'generation') else None, component)
        generation = self.legacy.translate('generation', {**envs['generation'], 'KLING_API': 'kk', 'VEEVEE_KLING': '1'})
        self.assertNotIn('KLING_API_HOST', generation, 'the documented default host needs no variable')
        self.assertEqual(generation['VEEVEE_PROVIDER_MEDIA_HOSTS'], 'cdn.example,h1.inkwai.com,cdn.klingai.com')
        both = self.legacy.translate('generation', {**envs['generation'], 'VEEVEE_KLING': '1', 'VEEVEE_MAGNIFIC_UPSCALE': '1'})
        self.assertEqual(both['VEEVEE_PROVIDER_MEDIA_HOSTS'],
                         'cdn.example,cdn-magnific.freepik.com,ai-statics.magnific.com,h1.inkwai.com,cdn.klingai.com')
        self.assertNotIn('KLING_API', both, 'switched on without a key: Kling jobs fail as not configured, nothing else changes')
        for host in ('http://api.klingai.com', 'https://evil.example', 'https://api.klingai.com.evil.example', 'https://klingai.com',
                     'https://api.klingai.com:8443', 'https://api.klingai.com/v2', 'https://user@api.klingai.com'):
            for component in ('api', 'generation'):
                with self.subTest(host=host, component=component), self.assertRaises(self.legacy.LegacyConfigError):
                    self.legacy.translate(component, {**envs[component], 'VEEVEE_KLING': '1', 'KLING_API_HOST': host})

    def test_openai_switch_and_key_reach_only_the_generation_worker(self):
        envs = {'api': self.api_env(), 'mcp': self.api_env(), 'agent': self.api_env(),
                **{kind: self.worker_env(kind) for kind in ('generation', 'export', 'scheduler')}}
        for component, env in envs.items():
            off = self.legacy.translate(component, {**env, 'OPENAI_API_KEY': 'ok'})
            self.assertFalse({'VEEVEE_OPENAI_IMAGE', 'OPENAI_API_KEY'} & set(off), 'a key set ahead of the flag stays out of Django')
            on = self.legacy.translate(component, {**env, 'OPENAI_API_KEY': 'ok', 'VEEVEE_OPENAI_IMAGE': '1'})
            self.assertEqual(on['VEEVEE_OPENAI_IMAGE'], '1', component)
            # Only the generation worker calls OpenAI; the API, MCP and agent quote and admit but never hold the key.
            self.assertEqual(on.get('OPENAI_API_KEY'), 'ok' if component == 'generation' else None, component)
            self.assertEqual(on.get('VEEVEE_PROVIDER_MEDIA_HOSTS'), off.get('VEEVEE_PROVIDER_MEDIA_HOSTS'), 'images come back inline')
        self.assertIn('OPENAI_API_KEY', self.legacy.MCP_DENIED)
        generation = self.legacy.translate('generation', {**envs['generation'], 'VEEVEE_OPENAI_IMAGE': '1'})
        self.assertNotIn('OPENAI_API_KEY', generation, 'switched on without a key: OpenAI jobs fail as not configured')

    def test_web_push_keys_reach_only_the_api_and_the_scheduler(self):
        keys = {'VEEVEE_WEB_PUSH_PUBLIC_KEY': 'pub', 'VEEVEE_WEB_PUSH_PRIVATE_KEY': 'priv', 'VEEVEE_WEB_PUSH_SUBJECT': 'mailto:ops@example.invalid'}
        envs = {'api': self.api_env(), 'mcp': self.api_env(), **{kind: self.worker_env(kind) for kind in ('generation', 'export', 'scheduler')}}
        for component, env in envs.items():
            translated = self.legacy.translate(component, {**env, **keys})
            expected = keys if component in ('api', 'scheduler') else {}
            self.assertEqual({key: translated[key] for key in keys if key in translated}, expected, component)
            self.assertFalse(set(keys) & set(self.legacy.translate(component, env)), component)

    def test_kling_result_hosts_pass_the_provider_media_fetcher(self):
        import socket
        from apps.integrations.remote import UnsafeMediaURL, validated_target
        public = lambda host, port, type=None: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443))]
        hosts = self.legacy.translate('generation', {**self.worker_env('generation'), 'VEEVEE_KLING': '1'})['VEEVEE_PROVIDER_MEDIA_HOSTS'].split(',')
        # Kling's documented result URL shape; signed query strings are kept.
        for url in ('https://h1.inkwai.com/bs2/upload-ylab-stunt/1fa0ac67d8ce6cd55b50d68b967b3a59.png',
                    'https://cdn.klingai.com/bs2/upload-kling-api/0923471513/image/a-0.png?x-kcdn-sig=t'):
            self.assertEqual(validated_target(url, hosts, public)[0], url.split('/')[2])
        for url in ('https://h2.inkwai.com/x.png', 'https://p1-kling.klingai.com/x.png', 'http://h1.inkwai.com/x.png'):
            with self.subTest(url=url), self.assertRaises(UnsafeMediaURL):
                validated_target(url, hosts, public)

    def test_worker_mapping_matches_the_old_launcher(self):
        generation = self.legacy.translate('generation', self.worker_env('generation'))
        self.assertEqual((generation['VEEVEE_LEASE_PREFIX'], generation['VEEVEE_NAMING_PREFIX']), ('lease:g4preview:x:', 'g4preview:y:'))
        self.assertEqual((generation['VEEVEE_PROVIDER_MEDIA_HOSTS'], generation['MOCK_GENERATION']), ('cdn.example', '0'))
        self.assertIn('VEEVEE_PAID_GUARD', generation)
        self.assertNotIn('VEEVEE_EXPORT_ADMISSION', generation)
        export = self.legacy.translate('export', self.worker_env('export'))
        self.assertEqual((export['VEEVEE_EXPORT_ADMISSION'], export['MOCK_GENERATION']), ('1', '1'))
        self.assertNotIn('VEEVEE_PAID_GUARD', export)
        self.assertNotIn('ARK_API_KEY', export)
        contract = self.legacy.preflight_contract('export', self.worker_env('export'))
        self.assertEqual(contract['rls_tables'], ['generations'])

    def test_managed_portraits_flag_and_worker_credentials(self):
        import json
        portrait = {'GOAL4_PREVIEW_PORTRAIT_CONFIGURATION': json.dumps({'read_environment': {'BYTEPLUS_ACCESS_KEY_ID': 'k', 'BYTEPLUS_SECRET_ACCESS_KEY': 's'}})}
        self.assertNotIn('VEEVEE_MANAGED_PORTRAITS', self.legacy.translate('api', self.api_env()), 'off unless the variable is set')
        self.assertNotIn('BYTEPLUS_ACCESS_KEY_ID', self.legacy.translate('generation', self.worker_env('generation')))
        on = {'VEEVEE_MANAGED_PORTRAITS': '1'}
        self.assertEqual(self.legacy.translate('api', {**self.api_env(), **on})['VEEVEE_MANAGED_PORTRAITS'], '1')
        for kind in ('generation', 'scheduler'):
            out = self.legacy.translate(kind, {**self.worker_env(kind), **on, **portrait})
            self.assertEqual((out['VEEVEE_MANAGED_PORTRAITS'], out['BYTEPLUS_ACCESS_KEY_ID']), ('1', 'k'), kind)
            self.assertFalse(any(key.startswith('GOAL4_') for key in out))
            with self.subTest(kind=kind), self.assertRaises(SystemExit):
                self.legacy.translate(kind, {**self.worker_env(kind), **on})     # flag without credentials: refuse
        export = self.legacy.translate('export', {**self.worker_env('export'), **on, **portrait})
        self.assertNotIn('VEEVEE_MANAGED_PORTRAITS', export)
        self.assertNotIn('BYTEPLUS_ACCESS_KEY_ID', export)
        api_without = {key: value for key, value in self.api_env().items() if key != 'GOAL4_PREVIEW_PORTRAIT_CONFIGURATION'}
        with self.assertRaises(SystemExit):
            self.legacy.translate('api', {**api_without, **on})

    def test_mcp_runs_as_the_api_role_without_any_provider_credential(self):
        import json
        env = {**self.api_env(), 'MAGNIFIC_API_KEY': 'mk', 'VEEVEE_MAGNIFIC_UPSCALE': '1', 'VEEVEE_KLING': '1', 'KLING_API': 'kk',
               'KLING_API_HOST': 'https://api-singapore.klingai.com', 'VEEVEE_OMNIHUMAN': '1', 'VEEVEE_MANAGED_PORTRAITS': '1',
               'VEEVEE_MCP': '1', 'MCP_QUOTE_SECRET': 'q' * 40, 'MCP_MAX_HOLD_SECONDS': '45'}
        api, mcp = self.legacy.translate('api', env), self.legacy.translate('mcp', env)
        self.assertEqual(mcp['DATABASE_URL'], api['DATABASE_URL'])
        self.assertEqual((mcp['VEEVEE_MEDIA_PREFIX'], mcp['GCP_ADC_JSON'], mcp['VEEVEE_INGRESS_SECRET']),
                         (api['VEEVEE_MEDIA_PREFIX'], api['GCP_ADC_JSON'], api['VEEVEE_INGRESS_SECRET']))
        for key in ('ARK_API_KEY', 'GOOGLE_API_KEY', 'SEEDANCE_MODEL', 'BYTEPLUS_ACCESS_KEY_ID', 'BYTEPLUS_SECRET_ACCESS_KEY',
                    'MAGNIFIC_API_KEY', 'KLING_API', 'VEEVEE_PORTRAIT_LIFECYCLE', 'VEEVEE_MANAGED_PORTRAITS'):
            self.assertNotIn(key, mcp, key)
        self.assertIn('ARK_API_KEY', api)
        # The same flags and paid-guard policy as the API, so availability and quotes agree with the web.
        self.assertEqual(json.loads(mcp['VEEVEE_PAID_GUARD']), json.loads(api['VEEVEE_PAID_GUARD']))
        self.assertEqual((mcp['MOCK_GENERATION'], mcp['VEEVEE_MAGNIFIC_UPSCALE'], mcp['VEEVEE_KLING'], mcp['VEEVEE_OMNIHUMAN']), ('0', '1', '1', '1'))
        self.assertEqual(mcp['KLING_API_HOST'], 'https://api-singapore.klingai.com')
        self.assertEqual((mcp['VEEVEE_MCP'], mcp['MCP_QUOTE_SECRET'], mcp['MCP_MAX_HOLD_SECONDS'], mcp['PORT']), ('1', 'q' * 40, '45', '8080'))
        self.assertNotIn('MCP_QUOTE_SECRET', api)
        self.assertEqual(self.legacy.preflight_contract('mcp', env), {'role': 'goal4_green_preview_api'})
        with self.assertRaises(SystemExit):
            self.legacy.translate('mcp', self.api_env(role='goal4_green_preview_worker'))

    def test_agent_worker_runs_as_the_api_role_with_only_the_gemini_key(self):
        import json
        env = {**self.api_env(), 'MAGNIFIC_API_KEY': 'mk', 'VEEVEE_MAGNIFIC_UPSCALE': '1', 'VEEVEE_KLING': '1', 'KLING_API': 'kk',
               'KLING_API_HOST': 'https://api-singapore.klingai.com', 'VEEVEE_OMNIHUMAN': '1', 'VEEVEE_MANAGED_PORTRAITS': '1',
               'VEEVEE_WEB_PUSH_PUBLIC_KEY': 'pub', 'VEEVEE_WEB_PUSH_PRIVATE_KEY': 'priv', 'VEEVEE_WEB_PUSH_SUBJECT': 'mailto:x@example.invalid',
               'VEEVEE_MCP': '1', 'MCP_QUOTE_SECRET': 'q' * 40, 'MCP_MAX_HOLD_SECONDS': '45', 'VEEVEE_AGENT_WORKER_SLOTS': '3'}
        api, agent = self.legacy.translate('api', env), self.legacy.translate('agent', env)
        self.assertEqual(agent['DATABASE_URL'], api['DATABASE_URL'])
        self.assertEqual(self.legacy.preflight_contract('agent', env), {'role': 'goal4_green_preview_api'})
        self.assertEqual((agent['VEEVEE_MEDIA_PREFIX'], agent['GCP_ADC_JSON']), (api['VEEVEE_MEDIA_PREFIX'], api['GCP_ADC_JSON']))
        # GOOGLE_API_KEY (on Vertex AI, GCP_ADC_JSON plus its optional target and region) is the only provider credential;
        # nothing the agent loop never uses reaches it.
        self.assertEqual(self.legacy.AGENT_KEYS, frozenset({'GOOGLE_API_KEY', 'GOOGLE_VERTEX_IMPERSONATE_SA', 'GOOGLE_VERTEX_LOCATION'}))
        self.assertEqual(agent['GOOGLE_API_KEY'], 'google')
        providers = self.legacy.PROVIDER_KEYS | self.legacy.BYTEPLUS_KEYS | {'MAGNIFIC_API_KEY', 'KLING_API'}
        self.assertEqual(providers & set(agent), {'GOOGLE_API_KEY'})
        for key in ('ARK_API_KEY', 'SEEDANCE_MODEL', 'BYTEPLUS_ACCESS_KEY_ID', 'BYTEPLUS_SECRET_ACCESS_KEY', 'MAGNIFIC_API_KEY', 'KLING_API',
                    'VEEVEE_PORTRAIT_LIFECYCLE', 'VEEVEE_MANAGED_PORTRAITS', 'VEEVEE_WEB_PUSH_PUBLIC_KEY', 'VEEVEE_WEB_PUSH_PRIVATE_KEY',
                    'VEEVEE_WEB_PUSH_SUBJECT', 'VEEVEE_INGRESS_SECRET', 'PORT', 'VEEVEE_MCP', 'MCP_MAX_HOLD_SECONDS',
                    'VEEVEE_LEASE_PREFIX', 'VEEVEE_NAMING_PREFIX'):
            self.assertNotIn(key, agent, key)
        self.assertFalse(any(key.startswith('GOAL4_') for key in agent))
        # The API's flags and paid-guard policy, so tool availability and quotes agree with the web and MCP.
        self.assertEqual(json.loads(agent['VEEVEE_PAID_GUARD']), json.loads(api['VEEVEE_PAID_GUARD']))
        self.assertEqual((agent['MOCK_GENERATION'], agent['VEEVEE_MAGNIFIC_UPSCALE'], agent['VEEVEE_KLING'], agent['VEEVEE_OMNIHUMAN']),
                         ('0', '1', '1', '1'))
        self.assertEqual(agent['KLING_API_HOST'], 'https://api-singapore.klingai.com')
        self.assertEqual((agent['MCP_QUOTE_SECRET'], agent['VEEVEE_AGENT_WORKER_SLOTS']), ('q' * 40, '3'))
        self.assertNotIn('VEEVEE_AGENT_WORKER_SLOTS', api)
        self.assertNotIn('MCP_QUOTE_SECRET', api)
        unpaid = self.legacy.translate('agent', self.api_env(paid=None))
        self.assertNotIn('GOOGLE_API_KEY', unpaid)
        self.assertEqual(unpaid['MOCK_GENERATION'], '1')
        with self.assertRaises(SystemExit):
            self.legacy.translate('agent', self.api_env(role='goal4_green_preview_worker'))

    def test_vertex_switch_reaches_every_service_and_its_target_and_region_only_the_gemini_callers(self):
        target = 'veevee-vertex@veevee-project.iam.gserviceaccount.com'
        vertex = {'GOOGLE_GENAI_BACKEND': 'vertex', 'GOOGLE_VERTEX_IMPERSONATE_SA': target, 'GOOGLE_VERTEX_LOCATION': 'us-central1'}
        keys = {key: value for key, value in vertex.items() if key != 'GOOGLE_GENAI_BACKEND'}
        for component in ('api', 'agent', 'mcp'):
            out = self.legacy.translate(component, {**self.api_env(), **vertex})
            self.assertEqual(out['GOOGLE_GENAI_BACKEND'], 'vertex', component)
            held = {key: out[key] for key in keys if key in out}
            self.assertEqual(held, {} if component == 'mcp' else keys, component)
            if component != 'mcp':
                # Application Default Credentials are the GCS service account every service already holds, in its project.
                self.assertTrue(out['GCP_ADC_JSON'] and out['GCP_PROJECT_ID'], component)
        for kind in ('generation', 'scheduler', 'export'):
            out = self.legacy.translate(kind, {**self.worker_env(kind), **vertex})
            self.assertEqual(out['GOOGLE_GENAI_BACKEND'], 'vertex', kind)
            self.assertEqual({key: out[key] for key in keys if key in out}, keys if kind == 'generation' else {}, kind)
        # Unset, nothing reaches Django, whatever the service holds; 'gemini' passes only the switch.
        self.assertEqual(self.legacy.translate('api', {**self.api_env(), **keys}), self.legacy.translate('api', self.api_env()))
        gemini = self.legacy.translate('generation', {**self.worker_env('generation'), **vertex, 'GOOGLE_GENAI_BACKEND': 'gemini'})
        self.assertEqual(gemini['GOOGLE_GENAI_BACKEND'], 'gemini')
        self.assertFalse(set(keys) & set(gemini))
        # The switch alone is enough (the ADC identity itself, the global location); a bad target or region, or an
        # unknown backend, refuses to start.
        for component, env in (('api', self.api_env()), ('generation', self.worker_env('generation'))):
            alone = self.legacy.translate(component, {**env, 'GOOGLE_GENAI_BACKEND': 'vertex'})
            self.assertEqual((alone['GOOGLE_GENAI_BACKEND'], set(keys) & set(alone)), ('vertex', set()), component)
        for component, env in (('agent', {**self.api_env(), **vertex, 'GOOGLE_VERTEX_LOCATION': 'us central'}),
                               ('api', {**self.api_env(), **vertex, 'GOOGLE_VERTEX_IMPERSONATE_SA': 'someone@example.com'}),
                               ('generation', {**self.worker_env('generation'), **vertex, 'GOOGLE_VERTEX_IMPERSONATE_SA': 'not-an-email'}),
                               ('scheduler', {**self.worker_env('scheduler'), 'GOOGLE_GENAI_BACKEND': 'Vertex'})):
            with self.subTest(component=component, env=sorted(env)), self.assertRaises(SystemExit):
                self.legacy.translate(component, env)

    def test_refuses_mismatched_or_unsafe_configuration(self):
        for component, env in (('generation', self.worker_env('export')),
                               ('generation', self.worker_env('generation', historical_replay_authorized=True)),
                               ('export', self.worker_env('export', paid=self.paid, paid_providers_authorized=True)),
                               ('generation', self.worker_env('generation', lease_prefix='lease:other:')),
                               ('api', self.api_env(role='goal4_green_preview_worker')),
                               ('api', self.api_env(database='other'))):
            with self.subTest(component=component), self.assertRaises(SystemExit):
                self.legacy.translate(component, env)
        from unittest.mock import patch
        with patch.object(self.legacy, 'CA_SHA256', '0' * 64), self.assertRaises(SystemExit):
            self.legacy.translate('api', self.api_env())

    def test_preflight_fails_closed(self):
        class Result:
            def __init__(self, row):
                self.row = row

            def fetchone(self):
                return self.row

        class Connection:
            def __init__(self, answers):
                self.answers = answers

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                text = query if isinstance(query, str) else repr(query)
                for marker, row in self.answers:
                    if marker in text:
                        return Result(row)
                raise AssertionError(text)

        good = [('pg_control_system', ('railway', 'goal4_green_preview_worker', self.legacy.SYSTEM_IDENTIFIER)),
                ('pg_stat_ssl', (True,)), ('django_migrations', (60,)), ('pg_roles', (False,) * 6),
                ('relrowsecurity', (True,)), ('held_generations', (0,))]
        contract = {'role': 'goal4_green_preview_worker', 'rls_tables': ['generations'], 'hidden_job_contracts': {'generations': ['id']}}
        self.legacy.preflight('url', contract, connect=lambda url: Connection(good))
        repeated_contract = {**contract, 'rls_tables': ['generations'] * 6}
        with mock.patch('psycopg.connect', return_value=Connection(good)) as connect:
            self.legacy.preflight('url', repeated_contract)
        connect.assert_called_once_with('url', prepare_threshold=None)
        for index, bad in ((0, ('railway', 'someone_else', self.legacy.SYSTEM_IDENTIFIER)), (1, (False,)), (2, (59,)),
                           (3, (False, True, False, False, False, False)), (4, (False,)), (5, (3,))):
            answers = list(good)
            answers[index] = (good[index][0], bad)
            with self.subTest(index=index), self.assertRaises(SystemExit):
                self.legacy.preflight('url', contract, connect=lambda url, a=answers: Connection(a))


class CheckPoolerTests(SimpleTestCase):
    def test_the_expected_session_is_the_profile_of_the_component(self):
        from deploy import check_pooler
        self.assertEqual(check_pooler.expected('generation'), {'application_name': 'veevee-generation',
            'statement_timeout': '60000', 'idle_in_transaction_session_timeout': '60000'})

    def test_the_url_is_the_one_the_entrypoint_would_use_with_the_pooler_variable(self):
        from deploy import check_pooler
        env = {'GOAL4_PREVIEW_WORKER_CONFIGURATION': 'unused'}
        with mock.patch.object(check_pooler.legacy_config, 'translate', return_value={
                'DATABASE_URL': 'postgresql://role:pw@green-pgbouncer.railway.internal:6432/veevee_scheduler',
                'VEEVEE_DB_POOLED': '1'}) as translate:
            url = check_pooler.database_url('scheduler', 'green-pgbouncer.railway.internal:6432', env)
        self.assertEqual(translate.call_args.args[1]['VEEVEE_DB_POOLER'], 'green-pgbouncer.railway.internal:6432')
        self.assertEqual(dict(parse_qsl(urlsplit(url).query)), {})  # no CA variable here: nothing is added

    def test_a_mismatch_fails_and_never_prints_the_url(self):
        from deploy import check_pooler
        wrong = {'application_name': 'veevee-api', 'statement_timeout': '0', 'idle_in_transaction_session_timeout': '0'}
        output = io.StringIO()
        with mock.patch.object(check_pooler, 'database_url', return_value='postgresql://role:secret@h:1/x'), \
                mock.patch.object(check_pooler, 'observed', return_value=('role', wrong)), contextlib.redirect_stdout(output):
            status = check_pooler.main(['check_pooler', 'scheduler', 'green-pgbouncer.railway.internal:6432'], {})
        self.assertEqual(status, 1)
        self.assertIn('MISMATCH', output.getvalue())
        self.assertNotIn('secret', output.getvalue())

    def test_the_matching_session_passes(self):
        from deploy import check_pooler
        output = io.StringIO()
        with mock.patch.object(check_pooler, 'database_url', return_value='postgresql://role:pw@h:1/x'), \
                mock.patch.object(check_pooler, 'observed', return_value=('role', check_pooler.expected('api'))), \
                contextlib.redirect_stdout(output):
            self.assertEqual(check_pooler.main(['check_pooler', 'api', 'green-pgbouncer.railway.internal:6432'], {}), 0)
        self.assertTrue(output.getvalue().rstrip().endswith('OK'))

    def test_a_session_under_another_role_fails(self):
        from deploy import check_pooler
        output = io.StringIO()
        with mock.patch.object(check_pooler, 'database_url', return_value='postgresql://veevee_worker:pw@h:1/x'), \
                mock.patch.object(check_pooler, 'observed', return_value=('veevee_api', check_pooler.expected('scheduler'))), \
                contextlib.redirect_stdout(output):
            self.assertEqual(check_pooler.main(['check_pooler', 'scheduler', 'green-pgbouncer.railway.internal:6432'], {}), 1)
        self.assertIn('role=veevee_api expected=veevee_worker MISMATCH', output.getvalue())
        self.assertTrue(output.getvalue().rstrip().endswith('FAILED'))

    def test_the_admin_form_only_runs_a_show_or_one_alias_reset_on_a_private_pooler(self):
        from deploy import check_pooler
        for pooler, command in (('green-pgbouncer.railway.internal:6432', 'DROP TABLE x'), ('example.com:6432', 'SHOW POOLS'),
                                ('green-pgbouncer.railway.internal:6432', 'KILL pgbouncer'), ('green-pgbouncer.railway.internal:6432', 'SHUTDOWN')):
            with self.subTest(pooler=pooler, command=command), self.assertRaises(SystemExit):
                check_pooler.admin(pooler, command, 'unused')
