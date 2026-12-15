import re
import math
from django.conf import settings
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response
from apps.authentication.session import lookup
from .models import AppSetting, UserLimit

from apps.generation.services.admission import LANE_DEFAULT, LANE_MAX, LANE_SETTING, PER_USER_DEFAULT, PER_USER_MAX

LIMITS = {'maxPromptLength': (30000, 1, None), 'maxConcurrentJobs': (PER_USER_DEFAULT, 1, PER_USER_MAX),
          LANE_SETTING: (LANE_DEFAULT, 1, LANE_MAX),
          # Agent (MCP) spending: estimator cents per user per trailing day, and queued-or-running agent jobs.
          'mcpDailyCapCents': (300000, 1, 1000000), 'mcpActiveJobs': (4, 1, 8),
          # Board AI (Create with AI): estimator cents per user per calendar month. The default is the ceiling, so
          # no cap applies until an admin sets one.
          'boardAiMonthlyCapCents': (10000000, 1, 10000000),
          # Board feature switches: 1 is on (the default), 0 is off. See apps.canvas.switches.
          'boardAiEnabled': (1, 0, 1),
          # The Agents tab (apps.agents.limits): agentsEnabled is a switch whose unset state means admins only, see
          # that module. Run caps are per user; the daily cap and total concurrent runs are account-wide.
          'agentsEnabled': (0, 0, 1), 'agentActiveRuns': (2, 1, 8), 'agentMaxStepsPerRun': (40, 1, 200),
          'agentMaxRunCostCents': (1000, 1, 100000), 'agentGlobalDailyCapCents': (20000, 1, 10000000),
          'agentMaxConcurrentRuns': (8, 1, 50),
          # Attachment limits the Agents tab reads: size and duration caps, and a 1/0 switch per media kind.
          'agentAttachMaxMb': (20, 1, 100), 'agentAttachMaxVideoSeconds': (300, 1, 3600),
          'agentAttachMaxAudioSeconds': (600, 1, 7200), 'agentAttachImages': (1, 0, 1), 'agentAttachDocuments': (1, 0, 1),
          'agentAttachVideo': (1, 0, 1), 'agentAttachAudio': (1, 0, 1)}
GLOBAL_ONLY = {LANE_SETTING, 'agentGlobalDailyCapCents', 'agentMaxConcurrentRuns'}        # account-wide provider limits: no per-user override
UNSETTABLE = {'agentsEnabled'}      # global rows an admin may delete, because no row has a meaning of its own
USER_LIMITS = {key: value for key, value in LIMITS.items() if key not in GLOBAL_ONLY}
# What the composer reads back through /api/settings; agent limits are enforced by apps.mcp_auth instead.
COMPOSER_LIMITS = {key: value for key, value in USER_LIMITS.items() if not key.startswith(('mcp', 'boardAi', 'agent'))}

def parse(raw, definition):
    fallback, minimum, maximum = definition
    # ECMAScript TrimString includes BOM and Unicode separators; digits remain
    # ASCII. parseInt then converts to IEEE-754 Number, including overflow.
    whitespace = '\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
    match = re.match(r'^([+-]?[0-9]+)', (raw or '').lstrip(whitespace))
    try:
        numeric = float(match[1]) if match else float('nan')
        value = int(numeric) if math.isfinite(numeric) else fallback
    except (ValueError, OverflowError):
        value = fallback
    if value < minimum:
        return fallback
    return value if maximum is None else min(value, maximum)

@api_view(['GET'])
@authentication_classes([])
@permission_classes([])
def effective_settings(request):
    user = lookup(request)
    if user is None:
        return Response({'error': 'UNAUTHENTICATED'}, status=401)
    globals = dict(AppSetting.objects.filter(key__in=COMPOSER_LIMITS).values_list('key', 'value'))
    overrides = dict(UserLimit.objects.filter(user_id=user.id, key__in=COMPOSER_LIMITS).values_list('key', 'value'))
    response = Response({key: parse(overrides[key] if key in overrides else globals.get(key), definition) for key, definition in COMPOSER_LIMITS.items()})
    if hasattr(request, 'renewed_session'):
        response.set_cookie('veevee_session', request.renewed_session, max_age=30*24*60*60, httponly=True, samesite='Lax', secure=settings.SESSION_COOKIE_SECURE, path='/')
    return response
