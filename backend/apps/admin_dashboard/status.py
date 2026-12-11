"""Live read-only dependency checks. Tests inject transports, never credentials."""
import json
import os
import re
import subprocess
import time
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from django.db import connections
from apps.common.leases import now_ms
from apps.generation.models import Generation
from apps.generation.model_registry import provider_model_id
from apps.media.storage import get_storage
from apps.media.keys import media_key_from_ref
from apps.canvas.views import reply, failure
from .admin_api import node_route, admin_gate
from .queries import query


def outcome(status, detail): return {'status': status, 'detail': detail}


def http_status(url, headers=None, timeout=5):
    try:
        with urlopen(Request(url, headers=headers or {}), timeout=timeout) as response:
            # Close without downloading a provider/media response body.
            return response.status
    except HTTPError as error:
        status = error.code
        error.close()
        return status


def provider_status(url, headers=None, timeout=5):
    """A provider metadata GET through the provider transport (no redirects, no proxy credentials, body bounded)."""
    from apps.integrations.transport import HttpTransport
    return HttpTransport(allowed_hosts={'generativelanguage.googleapis.com'}, timeout=timeout,
                         max_response_bytes=1024 * 1024).request('GET', url, headers=headers or {}).status


def gemini(transport=provider_status, model='Nano Banana Pro', vertex_check=None):
    from apps.integrations import google_genai
    if google_genai.is_vertex():
        return (vertex_check or vertex)()
    # Model metadata read (models.get); no generation is requested.
    key = os.environ.get('GOOGLE_API_KEY')
    if not key: return outcome('unknown', 'GOOGLE_API_KEY not set')
    status = transport('https://generativelanguage.googleapis.com/v1beta/models/' + provider_model_id(model, {}), {'x-goog-api-key': key})
    return outcome('ok' if 200 <= status < 300 else 'error', 'HTTP 200' if 200 <= status < 300 else f'HTTP {status}')


def vertex():
    """Vertex AI has no models.get to read without a model call, so the check is the credential itself: Application
    Default Credentials (as the impersonated service account, when set) must mint an access token, one OAuth call."""
    from apps.integrations import google_genai
    from apps.integrations.errors import ProviderError
    if not google_genai.configured():
        return outcome('unknown', google_genai.VERTEX_MISSING)
    try:
        google_genai.auth_headers()
    except ProviderError as error:
        return outcome('error', 'Vertex AI: ' + str(error))
    return outcome('ok', 'Vertex AI: access token minted (no model call)')


def higgsfield():
    # This check never exchanges a refresh token or calls a provider tool.
    try:
        token = json.loads(get_storage().read_private_buffer('settings/higgsfield-mcp-token.json'))
    except Exception:
        if os.environ.get('HIGGSFIELD_MCP_REFRESH_TOKEN') and os.environ.get('HIGGSFIELD_MCP_CLIENT_ID'):
            token = {}
        else:
            try:
                token = json.loads(Path('.higgsfield-mcp-token.json').read_text())
                token.setdefault('obtained_at', now_ms())
            except Exception:
                return outcome('unknown', 'No Higgsfield token found (storage backend/env/local file)')
    fresh = token.get('access_token') and token.get('obtained_at') and token.get('expires_in') and now_ms() < token['obtained_at'] + (token['expires_in'] - 300)*1000
    return outcome('ok', 'Cached access token fresh') if fresh else outcome('unknown', 'Token present but access token not fresh — refresh not triggered')


def configured(key):
    return outcome('ok', key + ' set (config-presence only)') if os.environ.get(key) else outcome('unknown', key + ' not set')


def kling():
    # Production gives KLING_API to the generation worker only; the API process that serves this page never holds it.
    from django.conf import settings
    if not os.environ.get('KLING_API') and getattr(settings, 'VEEVEE_KLING', False):
        return outcome('unknown', 'Enabled (VEEVEE_KLING); KLING_API is held by the generation worker, not this API process')
    return configured('KLING_API')


def openai():
    # Production gives OPENAI_API_KEY to the generation worker only; the API process that serves this page never holds it.
    from django.conf import settings
    if not os.environ.get('OPENAI_API_KEY') and getattr(settings, 'VEEVEE_OPENAI_IMAGE', False):
        return outcome('unknown', 'Enabled (VEEVEE_OPENAI_IMAGE); OPENAI_API_KEY is held by the generation worker, not this API process')
    return configured('OPENAI_API_KEY')


def omnihuman():
    # The generation worker submits and polls; cancellation runs in this API process with the same pair.
    from apps.integrations.byteplus import config_from_env
    config = config_from_env()
    if config['ak'] and config['sk']:
        return outcome('ok', 'BytePlus AK/SK configured (config-presence only; cv/ap-singapore-1)')
    return outcome('unknown', 'BytePlus AK/SK not set')


def omni():
    from apps.generation.providers import omni as provider
    from apps.integrations.errors import ProviderError
    try:
        provider.authentication(os.environ)
    except ProviderError as error:
        return outcome('error', 'Vertex AI Omni: ' + str(error))
    return outcome('ok', 'Vertex AI: access token minted for Omni (model access needs a canary)')


def postgres():
    query('SELECT 1 AS ready')
    return outcome('ok', 'select 1 ok')


def db_connections():
    from apps.common import db_usage
    usage = db_usage.snapshot()
    detail = db_usage.summary(usage)
    return outcome('error', f'Near the connection limit: {detail}') if db_usage.is_high(usage) else outcome('ok', detail)


def generation_indexes():
    names = [index.name for index in Generation._meta.indexes]
    actual = {row['name']: row['valid'] for row in query("SELECT i.relname AS name,x.indisvalid AS valid FROM pg_index x JOIN pg_class i ON i.oid=x.indexrelid JOIN pg_class t ON t.oid=x.indrelid JOIN pg_namespace n ON n.oid=t.relnamespace WHERE n.nspname=current_schema() AND t.relname='generations'")}
    missing = [name for name in names if name not in actual]
    invalid = [name for name in names if actual.get(name) is False]
    parts = (['missing: ' + ', '.join(missing)] if missing else []) + (['invalid: ' + ', '.join(invalid)] if invalid else [])
    return outcome('error', '; '.join(parts)) if parts else outcome('ok', f'{len(names)}/{len(names)} expected indexes valid')


def stuck_generations():
    now = now_ms()
    rows = query("""SELECT kind,count(*)::int AS count,min(updated_at)::bigint AS oldest FROM generations g WHERE status='running' AND
        ((kind='image' AND updated_at<%s) OR (kind='video' AND updated_at<%s) OR
        (kind='depth' AND updated_at<%s AND NOT EXISTS(SELECT 1 FROM depth_workers w WHERE w.current_job_id=g.id AND w.last_seen_at>=%s))) GROUP BY kind ORDER BY kind""",
        [now-600000, now-2700000, now-120000, now-45000])
    if not rows: return outcome('ok', 'No stuck running generations')
    summary = '; '.join(f"{row['kind']}: {row['count']} (oldest {max(0, (now-row['oldest'])//60000)}m)" for row in rows)
    return outcome('error', f"{sum(row['count'] for row in rows)} stuck — {summary}")


def storage():
    service = get_storage()
    reachable = service.check_connectivity()
    if reachable is False: return outcome('error', 'Media storage is not reachable')
    from apps.media.storage import GCSAdapter, S3Adapter
    label = f'GCS bucket {service.primary.bucket}' if isinstance(service.primary, GCSAdapter) else f'S3 bucket {service.primary.bucket}' if isinstance(service.primary, S3Adapter) else 'Media storage'
    return outcome('ok', label + ' reachable')


def ffmpeg():
    result = subprocess.run([os.environ.get('FFMPEG_PATH', 'ffmpeg'), '-version'], capture_output=True, text=True, timeout=3, check=True)
    line = result.stdout.split('\n', 1)[0]
    return outcome('ok', line[:160]) if re.match(r'ffmpeg version\s+', line, re.I) else outcome('error', 'ffmpeg executable returned an unexpected response')


def media_delivery(transport=http_status):
    key = None
    for row in Generation.objects.filter(status='succeeded').order_by('-updated_at').values('url', 'poster')[:20]:
        for value in (row['url'], row['poster']):
            if value:
                key = media_key_from_ref(value)
                if key: break
        if key: break
    if not key: return outcome('unknown', 'No recent stored media is available for a read probe')
    direct = get_storage().browser_url(key)
    if not direct: return outcome('error', 'Browser delivery fell back to proxying bytes through the function')
    status = transport(direct, {'Range': 'bytes=0-0'})
    return outcome('ok', f'Direct browser media read succeeded (HTTP {status}; object identity redacted)') if status in (200, 206) else outcome('error', f'Direct browser media read returned HTTP {status}')


def login_rate_limits():
    """Whether the per-address limits can see real client addresses, and what the limits blocked (counters: apps.mcp_auth.ratelimits)."""
    from django.conf import settings
    from apps.authentication.models import LoginAttempt
    from apps.mcp_auth.ratelimits import event_totals
    totals = event_totals()
    def day(name): return totals.get(name, (0, 0))[1]
    surfaces = ('login', 'oauth_register', 'oauth_token')
    trusted, untrusted = sum(day(f'address:trusted:{name}') for name in surfaces), sum(day(f'address:untrusted:{name}') for name in surfaces)
    blocked = '; '.join(f"{name} {totals.get('blocked:' + name, (0, 0))[0]}/{day('blocked:' + name)}"
                        for name in ('login_account', 'login_pair', 'login_address', 'oauth_register', 'oauth_token_address', 'oauth_token_client'))
    buckets = sorted({identifier[3:11] for identifier in LoginAttempt.objects.filter(identifier__startswith='ip:', created_at__gt=now_ms() - 3600000)
                      .values_list('identifier', flat=True)[:200]})[:10]
    detail = (f'Requests in 24h with a trusted client address: {trusted}, without: {untrusted}. Blocked this hour/24h: {blocked}.'
              + (f" Address buckets seen in the last hour: {', '.join(buckets)}." if buckets else ''))
    if not settings.VEEVEE_ADDRESS_RATE_LIMITS:
        return outcome('unknown', 'Per-address limits are switched off (VEEVEE_ADDRESS_RATE_LIMITS=0); the per-account login limit still applies. ' + detail)
    if not trusted:
        return outcome('unknown', 'No request in the last 24 hours carried a trusted client address, so per-address limits are standing down (per-account limits still apply). ' + detail)
    return outcome('ok', detail)


CHECKS = [
    ('gemini', 'Gemini / Nano Banana Pro', gemini),
    ('gemini-nano-banana-2-1', 'Gemini / Nano Banana 2.1', lambda: gemini(model='Nano Banana 2.1')),
    ('gemini-nano-banana-3', 'Gemini / Nano Banana 3', lambda: gemini(model='Nano Banana 3')),
    ('higgsfield', 'Higgsfield MCP', higgsfield),
    ('seedance', 'BytePlus ModelArk / Seedance', lambda: configured('ARK_API_KEY')), ('kling', 'KlingAI Image', kling),
    ('openai', 'OpenAI / GPT Image 2.5', openai),
    ('omni', 'Gemini Omni Flash 1.2', omni), ('omnihuman', 'BytePlus Vision / OmniHuman 2.0', omnihuman), ('postgres', 'Postgres', postgres), ('db-connections', 'Database Connections', db_connections), ('generation-indexes', 'Generation Indexes', generation_indexes),
    ('stuck-generations', 'Stuck Generations', stuck_generations), ('storage', 'Media Storage', storage),
    ('ffmpeg-runtime', 'ffmpeg Runtime', ffmpeg), ('media-delivery', 'Media Delivery', media_delivery),
    ('login-rate-limits', 'Login Rate Limits', login_rate_limits),
]

# A response deadline cannot cancel a running network/storage call. Keep its
# capacity reserved until it finishes, across subsequent diagnostic requests.
_probe_capacity = threading.BoundedSemaphore(len(CHECKS))
_probe_executor = ThreadPoolExecutor(max_workers=len(CHECKS), thread_name_prefix='dependency-probe')


def run_all_checks(checks=None, timeout_ms=5000):
    checks = CHECKS if checks is None else checks
    checked = now_ms()
    def work(check):
        started = time.monotonic()
        try:
            try: value = check()
            except Exception as error:
                from .runtime_audit import sanitize
                value = outcome('error', sanitize(str(error)))
            return {**value, 'latencyMs': int((time.monotonic()-started)*1000), 'checkedAt': now_ms()}
        finally: connections.close_all()
    started = time.monotonic()
    futures = []
    capacity = _probe_capacity
    for _, _, check in checks:
        if not capacity.acquire(blocking=False):
            futures.append(None)
            continue
        try:
            future = _probe_executor.submit(work, check)
        except Exception:
            capacity.release()
            raise
        future.add_done_callback(lambda completed: capacity.release())
        futures.append(future)
    results = []
    for (identifier, name, _), future in zip(checks, futures):
        if future is None:
            results.append({'id': identifier, 'name': name, **outcome('error', 'Diagnostic capacity busy'),
                            'latencyMs': 0, 'checkedAt': now_ms()})
            continue
        try: result = future.result(timeout=max(0, timeout_ms/1000-(time.monotonic()-started)))
        except TimeoutError:
            result = {**outcome('error', f'Timed out after {timeout_ms}ms'), 'latencyMs': int((time.monotonic()-started)*1000), 'checkedAt': now_ms()}
        except Exception:
            result = {**outcome('error', 'internal check error'), 'latencyMs': 0, 'checkedAt': now_ms()}
        results.append({**result, 'id': identifier, 'name': name})
    return {'checkedAt': checked, 'checks': results}


@node_route(['GET'])
def status_view(request):
    refused = admin_gate(request)[1]
    if refused: return refused
    try: return reply(request, run_all_checks())
    except Exception: return failure()
