"""Read the Green services' existing launcher configuration (transition shim).

The Green services keep their credentials in one JSON variable per service
(``GOAL4_PREVIEW_CONFIGURATION`` / ``GOAL4_PREVIEW_WORKER_CONFIGURATION``) that
the old env-injected launchers decoded. This module maps the same values onto
the named settings the versioned image uses, so the cutover changes only the
image and start command - never a variable - and rolling back is a redeploy.

Code blobs embedded in that configuration (overlays, gateway, paid guard) are
ignored: their behaviour now lives in reviewed source. Values are never logged.
"""
import base64
import hashlib
import json
import re
from urllib.parse import quote, urlsplit, urlunsplit

from apps.integrations import google_genai
from config import db_profile

API_VARIABLE = 'GOAL4_PREVIEW_CONFIGURATION'
WORKER_VARIABLE = 'GOAL4_PREVIEW_WORKER_CONFIGURATION'
DATABASE_HOST = 'green-postgres18.railway.internal:5432'
# Optional transaction-mode PgBouncer (infra/pgbouncer) in front of PostgreSQL: a service variable on the Green service,
# 'host:port' on Railway's private network. Set, the service connects to its own pooler alias instead of the direct
# host; unset, it connects directly as before, so the variable is also the instant rollback.
POOLER_VARIABLE = 'VEEVEE_DB_POOLER'
POOLER_HOST = re.compile(r'[a-z0-9][a-z0-9-]*\.railway\.internal:[0-9]{2,5}')
CA_SHA256 = '2779319ac43d325d695cbda0a53256dbde69d681c6b4719b217c2b82ec1e38bb'
SYSTEM_IDENTIFIER = '7694884166196781094'
MIGRATION_ROWS = (60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100, 101, 102, 103, 104, 105, 106, 107, 108, 109)  # 67 includes generation.0006 (additive cancellation reconciliation); 68 adds generation.0007 (explicit, audited folder name rename); 69-70 add generation.0008 and mcp_auth.0001 (additive agent access); 71 adds generation.0009 (concurrent generations.url index); 72-73 add canvas.0002 and projects.0002 (additive board and project roles); 74-75 add canvas.0003 and canvas.0004 (board version and saves); 76-78 add generation.0010 (nullable text-job output), canvas.0005 (board activity history) and canvas.0006 (board AI jobs table); 79-80 add canvas.0007 (board save changes) and canvas.0008 (custom shape packs); 81 adds assets.0007 (portrait media kind)
# 82-83 add canvas.0009 and canvas.0010 (shared work records and in-app notifications);
# 84 adds canvas.0011 (work relation kinds); 85 adds canvas.0012 (board media); 86 adds canvas.0013 (board templates, blueprints, usage, likes and comments); 87 adds canvas.0014 (board comments, notifications, presence and push subscriptions);
# 88-89 add canvas.0015 and canvas.0016 (facilitation timers, voting and private mode, then Talktracks); 90 adds canvas.0017 (Sidekicks, Sidekick chats, board visits and Flow output history);
# 91 adds canvas.0018 (board video captions); 92 adds canvas.0019 (format payload rows).
# 93-95 add agents.0003, agents.0004 and agents.0005 (Gemini agent conversation fields, the messages foreign key, and
# the grant, run, journal, event, inbox, chat asset and usage tables); 96-97 add generation.0011 and generation.0012
# (generations.agent_run_id and its concurrent partial index); 98 adds agents.0006 (the inbox composer column); 99 adds agents.0007 (the run thinking level);
# 100-101 add generation.0013 and projects.0003 (generations.layers, then project access and its user list).
# 102 adds canvas.0020 (the one-time notification push cutoff, data only); 103 adds generation.0014 (the missing-media marker).
# 104-105 add admin_dashboard.0004 and generation.0015 (dated provider rates and price policies, then user prices, provider
# usage, deleted-cost tombstones and cost-correction audit rows).
# 106 adds generation.0016 (user-price credits and their audit rows).
# 107 adds generation.0017 (native NB3 thread metadata).
# 108-109 add mcp_auth.0002 and generation.0018 (the $3,000 default agent daily cap, then the mask-chain index).
API_ROLE = 'goal4_green_preview_api'
PROVIDER_KEYS = {'ARK_API_KEY', 'ARK_BASE_URL', 'GOOGLE_API_KEY', 'SEEDANCE_MODEL', 'SEEDANCE_MODEL_FAST'}
BYTEPLUS_KEYS = {'BYTEPLUS_ACCESS_KEY_ID', 'BYTEPLUS_SECRET_ACCESS_KEY', 'BYTEPLUS_ARK_REGION', 'BYTEPLUS_ARK_HOST', 'BYTEPLUS_ARK_BASE_URL'}
PASS_THROUGH = ('PATH', 'RAILWAY_PROJECT_ID', 'RAILWAY_ENVIRONMENT_ID', 'RAILWAY_SERVICE_ID',
                'RAILWAY_DEPLOYMENT_ID', 'RAILWAY_REPLICA_ID', 'DEPTH_WORKER_TOKEN', 'VEEVEE_PUBLIC_APP_URL_OVERRIDE',
                'VEEVEE_MAGNIFIC_UPSCALE', 'VEEVEE_GEMINI_OMNI', 'VEEVEE_KLING', 'VEEVEE_OMNIHUMAN',
                'VEEVEE_OPENAI_IMAGE', 'VEEVEE_GENERATION_WORKER_SLOTS')
# Magnific output hosts, observed in live tasks; signed, expiring links. Video
# results come from cdn-magnific.freepik.com (2026-10-14), image results from
# ai-statics.magnific.com (2026-10-15).
MAGNIFIC_MEDIA_HOSTS = ('cdn-magnific.freepik.com', 'ai-statics.magnific.com')
# Kling image result hosts, not yet observed in a live task. h1.inkwai.com is the result-URL example in Kling's
# image API reference (kling.ai/document-api/api/image/3-0-omni/image-generation, read 2026-10-19);
# cdn.klingai.com is the host in published sample responses of the same API. The first live canary must confirm.
KLING_MEDIA_HOSTS = ('h1.inkwai.com', 'cdn.klingai.com')
# OmniHuman result host, observed in the approved live canary (task 2072219181, 2026-10-26); signed, expiring links.
OMNIHUMAN_MEDIA_HOSTS = ('v16m-default.tiktokcdn.com',)
# Vertex AI for every Gemini call (apps.integrations.google_genai), from Railway service variables. The switch
# GOOGLE_GENAI_BACKEND=vertex reaches every service, so the default models a job records (audio transcription, board
# text) agree with the worker that runs it and with its paid-guard quote. Vertex authenticates with the service account
# every service already holds (GCP_ADC_JSON, the GCS identity) in the project every service already names
# (GCP_PROJECT_ID). The optional impersonation target and region (VERTEX_KEYS) reach only the services that call Gemini -
# the API (voice notes, talktrack, admin status), the generation worker and the agent worker - and only while the switch
# is on; each of those refuses to start on Vertex with an unusable project, region or impersonation target.
GENAI_SWITCH = google_genai.SWITCH
VERTEX_KEYS = frozenset({google_genai.IMPERSONATE, google_genai.LOCATION})
VERTEX_COMPONENTS = ('api', 'generation', 'agent')
# The MCP service runs as the API role with the API's storage, never with provider credentials: only the generation
# worker calls providers. These keys never reach it, whatever the API configuration carries.
MCP_DENIED = PROVIDER_KEYS | BYTEPLUS_KEYS | VERTEX_KEYS | {'MAGNIFIC_API_KEY', 'KLING_API', 'OPENAI_API_KEY'}
MCP_KEYS = ('VEEVEE_MCP', 'MCP_QUOTE_SECRET', 'MCP_MAX_HOLD_SECONDS')
# Board notification Web Push (apps.canvas.push): the API offers subscriptions and the scheduler sends the pushes.
WEB_PUSH_KEYS = ('VEEVEE_WEB_PUSH_PUBLIC_KEY', 'VEEVEE_WEB_PUSH_PRIVATE_KEY', 'VEEVEE_WEB_PUSH_SUBJECT')
# The agent worker (apps.agents.worker) runs like the MCP service, as the API role with the API's storage, flags and
# paid-guard policy, and calls the same tools in-process. Its own LLM calls need Gemini, so GOOGLE_API_KEY and, on
# Vertex AI, the Vertex settings are the provider configuration it receives (AGENT_KEYS); every other provider key, the
# portrait lifecycle and pool, Web Push and the ingress secret (it serves no HTTP) stay out. It signs and checks its
# quotes with its own MCP_QUOTE_SECRET variable.
AGENT_KEYS = frozenset({'GOOGLE_API_KEY'}) | VERTEX_KEYS
AGENT_DENIED = (MCP_DENIED - AGENT_KEYS) | set(WEB_PUSH_KEYS) | {'VEEVEE_PORTRAIT_LIFECYCLE', 'VEEVEE_MANAGED_PORTRAITS',
                                                                 'VEEVEE_INGRESS_SECRET', 'PORT'}
AGENT_SERVICE_KEYS = ('MCP_QUOTE_SECRET', 'VEEVEE_AGENT_WORKER_SLOTS')
# Media on S3 while GCS is unavailable (GCP project suspended, 2026-12-09), from Railway service variables on every
# service. VEEVEE_MEDIA_S3=primary makes VEEVEE_MEDIA_S3_BUCKET the media store; =fallback keeps GCS primary and reads
# what GCS lacks from that bucket (the way back, until the S3 objects are copied to GCS). Writes stay under
# VEEVEE_MEDIA_PREFIX, so they never touch the bucket's older top-level objects and keep their names in GCS. Unset,
# media stays on GCS exactly as before, so unsetting is the rollback. The AWS key pair reaches only while it is set.
MEDIA_S3_SWITCH = 'VEEVEE_MEDIA_S3'
MEDIA_S3_MODES = ('primary', 'fallback')
AWS_CREDENTIAL_KEYS = ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY')
S3_BUCKET = re.compile(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]')
AWS_REGION = re.compile(r'[a-z]{2}(?:-[a-z]+)+-[0-9]')
# KLING_API_HOST may only name a Kling API origin (the key is sent there); see apps.generation.providers.kling.
KLING_HOST = re.compile(r'https://(?:[a-z0-9-]+\.)+klingai\.com/?')


class LegacyConfigError(SystemExit):
    pass


def need(condition, message):
    if not condition:
        raise LegacyConfigError('legacy configuration: ' + message)


def present(env):
    return 'DATABASE_URL' not in env and (API_VARIABLE in env or WORKER_VARIABLE in env)


def _common(cfg, env, *, browser_origins, app_origin):
    need(cfg.get('database') == 'railway', 'unexpected database')
    ca = base64.b64decode(cfg['ca_base64'])
    need(hashlib.sha256(ca).hexdigest() == CA_SHA256, 'database CA does not match the pinned certificate')
    adc = cfg['adc']
    need(isinstance(adc, dict) and adc.get('client_email'), 'service account missing')
    out = {key: env[key] for key in PASS_THROUGH if env.get(key)}
    out.update({
        'DATABASE_URL': f"postgresql://{cfg['role']}:{quote(cfg['database_password'], safe='')}@{DATABASE_HOST}/{cfg['database']}",
        'VEEVEE_DATABASE_CA_PEM': ca.decode(),
        'GCP_ADC_JSON': json.dumps(adc),
        'GCP_SERVICE_ACCOUNT_EMAIL': adc['client_email'],
        'GCP_MEDIA_BUCKET': 'aistudio-media-bucket',
        'GCP_PROJECT_ID': 'ais-project-for-gcp',
        'VEEVEE_MEDIA_BACKEND': 'gcs',
        'VEEVEE_MEDIA_PREFIX': cfg['media_prefix'],
        'DJANGO_SECRET_KEY': cfg['django_secret'],
        'AUTH_SECRET': cfg['auth_secret'],
        'DJANGO_ALLOWED_HOSTS': '127.0.0.1',
        'DJANGO_BROWSER_ORIGINS': browser_origins,
        'PUBLIC_APP_URL': env.get('VEEVEE_PUBLIC_APP_URL_OVERRIDE') or app_origin,
        'LOCAL_DATA_MODE': 'fixtures',
        'MOCK_GENERATION': '1',
        'MOCK_ASSET_PROVIDER': '1',
        'AWS_EC2_METADATA_DISABLED': 'true',
        'PYTHONUNBUFFERED': '1',
        'LANG': 'C.UTF-8',
    })
    out.pop('VEEVEE_PUBLIC_APP_URL_OVERRIDE', None)
    # The Magnific key reaches Django only while upscaling is switched on.
    if env.get('VEEVEE_MAGNIFIC_UPSCALE') == '1' and env.get('MAGNIFIC_API_KEY'):
        out['MAGNIFIC_API_KEY'] = env['MAGNIFIC_API_KEY']
    paid = cfg.get('paid')
    if paid:
        provider = paid['provider_environment']
        backend = env.get(GENAI_SWITCH) or 'gemini'
        need(backend in google_genai.BACKENDS, GENAI_SWITCH + ' must be gemini or vertex')
        need(set(provider) <= PROVIDER_KEYS and provider.get('ARK_API_KEY') and
             (backend == 'vertex' or provider.get('GOOGLE_API_KEY')), 'provider environment')
        guard = {key: value for key, value in paid['configuration'].items() if key != 'authorization'}
        out.update({key: value for key, value in provider.items() if key != 'GOOGLE_API_KEY' or backend == 'gemini'})
        out.update({'MOCK_GENERATION': '0', 'MOCK_ASSET_PROVIDER': '0', 'VEEVEE_PAID_GUARD': json.dumps(guard)})
    return out


def _kling(component, env, out):
    """``VEEVEE_KLING=1`` (a Railway service variable on the API and the generation worker) admits Kling images.
    Only the generation worker calls Kling (submit, poll, download), so only it receives the ``KLING_API`` service
    variable; an optional ``KLING_API_HOST`` must be a Kling host and reaches both, so their paid-guard quotes agree."""
    if env.get('VEEVEE_KLING') != '1' or component not in ('api', 'generation'):
        return out
    host = env.get('KLING_API_HOST')
    if host:
        need(KLING_HOST.fullmatch(host), 'KLING_API_HOST must be an https://<name>.klingai.com address')
        out['KLING_API_HOST'] = host
    if component == 'generation' and env.get('KLING_API'):
        out['KLING_API'] = env['KLING_API']
    return out


def _openai(component, env, out):
    """``VEEVEE_OPENAI_IMAGE=1`` (a Railway service variable on the API and the generation worker) admits GPT Image 2.5.
    Only the generation worker calls OpenAI, and the image comes back inline, so only it receives the
    ``OPENAI_API_KEY`` service variable and no media host is added."""
    if env.get('VEEVEE_OPENAI_IMAGE') == '1' and component == 'generation' and env.get('OPENAI_API_KEY'):
        out['OPENAI_API_KEY'] = env['OPENAI_API_KEY']
    return out


def _portrait_reads(env):
    reads = json.loads(env['GOAL4_PREVIEW_PORTRAIT_CONFIGURATION'])['read_environment']
    need(set(reads) <= BYTEPLUS_KEYS and reads.get('BYTEPLUS_ACCESS_KEY_ID') and reads.get('BYTEPLUS_SECRET_ACCESS_KEY'), 'portrait environment')
    return reads


def _managed_portraits(component, env, out):
    """``VEEVEE_MANAGED_PORTRAITS=1`` (a Railway service variable) turns on the automatic portrait pool. The API
    serves the Gallery, the generation worker registers assets and the scheduler expires them, so the two workers
    also need the BytePlus asset environment; without it they refuse to start rather than run half enabled."""
    if env.get('VEEVEE_MANAGED_PORTRAITS') != '1' or component not in ('api', 'generation', 'scheduler'):
        return out
    if component != 'api':
        need(env.get('GOAL4_PREVIEW_PORTRAIT_CONFIGURATION'), 'managed portraits need GOAL4_PREVIEW_PORTRAIT_CONFIGURATION on this worker')
        out.update(_portrait_reads(env))
    need(out.get('BYTEPLUS_ACCESS_KEY_ID'), 'managed portraits need the BytePlus portrait environment')
    out['VEEVEE_MANAGED_PORTRAITS'] = '1'
    return out


def _omnihuman(component, env, out):
    """``VEEVEE_OMNIHUMAN=1`` gives the generation worker, which submits, polls and downloads OmniHuman tasks, the
    existing BytePlus key pair from the portrait configuration; without it the worker refuses to start rather than
    fail paid jobs. The API's CVCancelTask uses the pair it already receives from that configuration."""
    if component == 'generation' and env.get('VEEVEE_OMNIHUMAN') == '1':
        need(env.get('GOAL4_PREVIEW_PORTRAIT_CONFIGURATION'), 'OmniHuman needs GOAL4_PREVIEW_PORTRAIT_CONFIGURATION on the generation worker')
        reads = _portrait_reads(env)
        out.update({key: reads[key] for key in ('BYTEPLUS_ACCESS_KEY_ID', 'BYTEPLUS_SECRET_ACCESS_KEY')})
    return out


def _web_push(component, env, out):
    """The VAPID key pair and contact reach only the API and the scheduler; unset, push stays off."""
    if component in ('api', 'scheduler'):
        out.update({key: env[key] for key in WEB_PUSH_KEYS if env.get(key)})
    return out


def _mcp(env, out):
    """The API's database role, storage, flags and paid-guard policy, minus every provider credential and the
    portrait lifecycle and pool (they need BytePlus keys); plus the MCP switch, quote secret and hold limit."""
    out = {key: value for key, value in out.items()
           if key not in MCP_DENIED | set(WEB_PUSH_KEYS) | {'VEEVEE_PORTRAIT_LIFECYCLE', 'VEEVEE_MANAGED_PORTRAITS'}}
    out.update({key: env[key] for key in MCP_KEYS if env.get(key)})
    out['PORT'] = env.get('PORT') or out['PORT']
    return out


def _agent(env, out):
    """The API's database role, storage, flags and paid-guard policy with ``AGENT_KEYS`` as the only provider
    credential; plus the agent worker's quote secret and run slots."""
    out = {key: value for key, value in out.items() if key not in AGENT_DENIED}
    out.update({key: env[key] for key in AGENT_SERVICE_KEYS if env.get(key)})
    return out


def translate(component, env):
    """Return the complete, allowlisted environment for ``component``."""
    return _pooled(component, env, _media_s3(env, _vertex(component, env, _translate(component, env))))


def _media_s3(env, out):
    """``VEEVEE_MEDIA_S3`` points every service's media at the S3 bucket (``primary``) or adds it as the read fallback
    behind GCS (``fallback``); a service with the switch on but no bucket, region, key pair or media prefix refuses to
    start. Unset, nothing changes."""
    mode = env.get(MEDIA_S3_SWITCH)
    if not mode:
        return out
    need(mode in MEDIA_S3_MODES, MEDIA_S3_SWITCH + ' must be primary or fallback')
    bucket, region = env.get('VEEVEE_MEDIA_S3_BUCKET', ''), env.get('VEEVEE_MEDIA_S3_REGION') or 'us-east-1'
    need(S3_BUCKET.fullmatch(bucket), MEDIA_S3_SWITCH + ' needs VEEVEE_MEDIA_S3_BUCKET naming an S3 bucket')
    need(AWS_REGION.fullmatch(region), 'VEEVEE_MEDIA_S3_REGION must name an AWS region')
    need(all(env.get(key) for key in AWS_CREDENTIAL_KEYS), MEDIA_S3_SWITCH + ' needs AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY on this service')
    need(out.get('VEEVEE_MEDIA_PREFIX'), MEDIA_S3_SWITCH + ' needs a media prefix, so writes never reach the bucket root')
    out = {**out, 'AWS_S3_BUCKET_NAME': bucket, 'AWS_REGION': region, **{key: env[key] for key in AWS_CREDENTIAL_KEYS}}
    if mode == 'primary':
        out['VEEVEE_MEDIA_BACKEND'] = 's3'
    else:
        out['GCS_MIGRATION_READ_FALLBACK'] = '1'
    return out


def _vertex(component, env, out):
    """``GOOGLE_GENAI_BACKEND`` reaches every component; on ``vertex`` the impersonation target and region reach the
    ``VERTEX_COMPONENTS``, which refuse to start without Application Default Credentials or with a project, region or
    target ``google_genai`` cannot use. Unset, nothing changes."""
    backend = env.get(GENAI_SWITCH)
    if not backend:
        return out
    need(backend in google_genai.BACKENDS, GENAI_SWITCH + ' must be gemini or vertex')
    out = {**out, GENAI_SWITCH: backend}
    if backend != 'vertex' or component not in VERTEX_COMPONENTS:
        return out
    out.update({key: env[key] for key in VERTEX_KEYS if env.get(key)})
    need(out.get('GCP_ADC_JSON'), f'{GENAI_SWITCH}=vertex needs the GCP_ADC_JSON service account on this service')
    try:
        google_genai.check(out)
    except google_genai.ProviderError as error:
        need(False, str(error))
    return out


def _pooled(component, env, out):
    """Point the database URL at the component's pooler alias when ``VEEVEE_DB_POOLER`` names a private-network pooler.

    The host is restricted to ``*.railway.internal`` because the role's password is sent to it."""
    pooler = env.get(POOLER_VARIABLE)
    if not pooler:
        return out
    need(POOLER_HOST.fullmatch(pooler), POOLER_VARIABLE + ' must be a *.railway.internal host:port')
    url = urlsplit(out['DATABASE_URL'])
    credentials = url.netloc.rpartition('@')[0]
    out['DATABASE_URL'] = urlunsplit(url._replace(netloc=f'{credentials}@{pooler}', path='/' + db_profile.alias(component)))
    out['VEEVEE_DB_POOLED'] = '1'
    return out


def _translate(component, env):
    if component == 'mcp':
        return _mcp(env, _translate('api', env))
    if component == 'agent':
        return _agent(env, _translate('api', env))
    if component == 'api':
        cfg = json.loads(env[API_VARIABLE])
        need(cfg.get('role') == API_ROLE, 'unexpected API role')
        out = _common(cfg, env, browser_origins=env.get('GOAL4_PREVIEW_BROWSER_ORIGINS', ''),
                      app_origin=env.get('GOAL4_PREVIEW_APP_ORIGIN', ''))
        out['VEEVEE_INGRESS_SECRET'] = cfg['ingress_secret']
        # The old launcher always served the gateway on 18081 (Railway's health check and domain target it).
        out['PORT'] = '18081'
        if cfg.get('new_exports'):
            out['VEEVEE_EXPORT_ADMISSION'] = '1'
        portraits = json.loads(env['GOAL4_PREVIEW_PORTRAIT_CONFIGURATION']) if env.get('GOAL4_PREVIEW_PORTRAIT_CONFIGURATION') else None
        if portraits:
            out.update(_portrait_reads(env))
            out['VEEVEE_PORTRAIT_LIFECYCLE'] = '1'
        return _web_push(component, env, _openai(component, env, _omnihuman(component, env, _kling(component, env, _managed_portraits(component, env, out)))))
    cfg = json.loads(env[WORKER_VARIABLE])
    need(cfg.get('kind') == component, 'configuration belongs to another worker')
    need(str(cfg.get('role', '')).startswith('goal4_') and cfg['role'].endswith('_worker'), 'unexpected worker role')
    need(cfg.get('historical_replay_authorized') is False, 'historical replay must stay disabled')
    need(cfg.get('paid_providers_authorized') is bool(cfg.get('paid')), 'paid authorization mismatch')
    need(not cfg.get('paid') or component in ('generation', 'scheduler'), 'paid providers on a non-generation worker')
    out = _common(cfg, env, browser_origins=cfg.get('browser_origins', cfg['browser_origin']),
                  app_origin=cfg.get('app_origin', cfg['browser_origin']))
    need(cfg['lease_prefix'].startswith('lease:g4preview:') and cfg['naming_prefix'].startswith('g4preview:'), 'namespace prefixes')
    out['VEEVEE_LEASE_PREFIX'] = cfg['lease_prefix']
    out['VEEVEE_NAMING_PREFIX'] = cfg['naming_prefix']
    hosts = cfg.get('provider_media_hosts', [])
    need(isinstance(hosts, list) and len(hosts) <= 8, 'provider media hosts')
    if env.get('VEEVEE_MAGNIFIC_UPSCALE') == '1':
        hosts = [*hosts, *(host for host in MAGNIFIC_MEDIA_HOSTS if host not in hosts)]
    if env.get('VEEVEE_KLING') == '1' and component == 'generation':
        hosts = [*hosts, *(host for host in KLING_MEDIA_HOSTS if host not in hosts)]
    if env.get('VEEVEE_OMNIHUMAN') == '1' and component == 'generation':
        hosts = [*hosts, *(host for host in OMNIHUMAN_MEDIA_HOSTS if host not in hosts)]
    out['VEEVEE_PROVIDER_MEDIA_HOSTS'] = ','.join(hosts)
    if cfg.get('new_exports'):
        out['VEEVEE_EXPORT_ADMISSION'] = '1'
    return _web_push(component, env, _openai(component, env, _omnihuman(component, env, _kling(component, env, _managed_portraits(component, env, out)))))


def preflight_contract(component, env):
    """Database facts every service must observe before it starts (from the old launchers)."""
    if component in ('api', 'mcp', 'agent'):
        return {'role': API_ROLE}
    cfg = json.loads(env[WORKER_VARIABLE])
    return {'role': cfg['role'], 'rls_tables': cfg['rls_tables'], 'hidden_job_contracts': cfg['hidden_job_contracts']}


def preflight(database_url, contract, connect=None):
    """Fail closed unless the connection is the expected database, role and job visibility."""
    if connect is None:
        from functools import partial
        import psycopg
        connect = partial(psycopg.connect, prepare_threshold=None)
    from psycopg import sql
    with connect(database_url) as db:
        identity = db.execute('SELECT current_database(), current_user, system_identifier::text FROM pg_control_system()').fetchone()
        need(tuple(identity) == ('railway', contract['role'], SYSTEM_IDENTIFIER), 'database identity')
        need(db.execute('SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()').fetchone()[0], 'database connection is not TLS')
        need(db.execute('SELECT count(*) FROM public.django_migrations').fetchone()[0] in MIGRATION_ROWS, 'migration history')
        if 'rls_tables' not in contract:
            return
        flags = db.execute('SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolreplication, rolinherit FROM pg_roles WHERE rolname = current_user').fetchone()
        need(not any(flags), 'worker role has elevated privileges')
        for table in contract['rls_tables']:
            need(db.execute('SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass', ('public.' + table,)).fetchone()[0], 'row security disabled')
        for table, columns in contract['hidden_job_contracts'].items():
            held = sql.SQL('goal4_preview_worker_holds.{}(jsonb_build_array({}))').format(
                sql.Identifier('held_' + table), sql.SQL(',').join(sql.SQL('{}::text').format(sql.Identifier(c)) for c in columns))
            if table == 'generations':
                held = sql.SQL("({}) AND status IN ('queued','running')").format(held)
            if table == 'media_export_items':
                held = sql.SQL('({}) OR goal4_preview_worker_holds.held_media_exports(jsonb_build_array(export_id::text))').format(held)
            need(db.execute(sql.SQL('SELECT count(*) FROM public.{} WHERE {}').format(sql.Identifier(table), held)).fetchone()[0] == 0,
                 'historical jobs are visible to the worker')
