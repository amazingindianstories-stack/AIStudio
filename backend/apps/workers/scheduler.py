"""UTC maintenance schedule; database slot leases deduplicate scheduler replicas.

Slot ownership is at-most-once dispatch, not an exactly-once external side-effect
promise. Recovery and archive deletion are idempotent; generation polling has
its own claim fencing. A crashed slot is retried by the next scheduled slot.
"""
import logging
import threading
import uuid
from apps.common import leases
from apps.common.resilience import recover
from . import maintenance

logger = logging.getLogger('veevee.maintenance')
_talktrack_job = threading.Lock()


def cleanup_exports():
    from apps.exports.services import cleanup_expired_archives
    from apps.media.storage import get_storage
    return cleanup_expired_archives(get_storage())


def check_db_connections():
    """Log (for the platform's log alerts) when PostgreSQL connection use reaches 80% of what it accepts."""
    from apps.common import db_usage
    usage = db_usage.snapshot()
    if db_usage.is_high(usage):
        logger.warning('Database connections near the limit: %s', db_usage.summary(usage))
    return {'ok': True, 'used': usage['used'], 'available': usage['available']}


def cleanup_image_sessions():
    from apps.generation.services.image_threads import cleanup_expired
    return cleanup_expired()


def cleanup_uploads():
    """Remove expired incomplete resumable uploads; READY rows and legacy keys without rows are never touched."""
    from apps.media.storage import get_storage
    from apps.media.uploads import cleanup_expired_uploads
    return cleanup_expired_uploads(get_storage(), limit=100)


def maintain_portraits():
    """Expire unused managed portraits, release stale pins, reconcile uncertain rows."""
    from apps.assets.managed_pool import janitor
    return janitor()


def process_portrait_uploads():
    """Register Gallery uploads first come first served (a few per pass) and finish pending portrait deletes."""
    from apps.assets.managed_pool import process_uploads
    return process_uploads()


def prune_board_saves():
    from apps.canvas.services import prune_board_saves as prune
    return prune()


def prune_board_activity():
    from apps.canvas.services import prune_board_activity as prune
    return prune()


def prune_board_notifications():
    from apps.canvas.services import prune_board_notifications as prune
    return prune()


def board_table_reminders():
    from apps.canvas.work_notifications import reminders
    return reminders()


def push_notifications():
    from apps.canvas.push import send_pending
    return send_pending()


def prune_notifications():
    from apps.canvas.notifications import prune
    return {'ok': True, 'deleted': prune()}


def _run_talktrack_jobs():
    from django.db import connection
    from apps.canvas.talktrack import process_jobs
    try:
        process_jobs()
    except Exception:
        logger.exception('Maintenance task failed: talktracks')
    finally:
        connection.close()
        _talktrack_job.release()


def process_talktracks():
    """Start the next Talktrack ffmpeg job in a background thread, one at a time, so a long encode never holds
    up the other handlers. No thread starts while no job is waiting."""
    from apps.canvas.talktrack import has_jobs
    if not _talktrack_job.acquire(blocking=False):
        return {'ok': True, 'started': False}
    try:
        if not has_jobs():
            _talktrack_job.release()
            return {'ok': True, 'started': False}
        threading.Thread(target=_run_talktrack_jobs, name='talktrack-jobs').start()
    except Exception:
        _talktrack_job.release()
        raise
    return {'ok': True, 'started': True}


def prune_flow_versions():
    from apps.canvas.flows import prune_flow_versions as prune
    return prune()


def resume_agent_runs():
    """Re-queue Agents tab runs whose agent worker stopped heartbeating; the next claim resumes from the journal."""
    from apps.agents.worker import reconcile_stale_runs
    return reconcile_stale_runs()


def default_handlers():
    from django.conf import settings
    handlers = {'depth': maintenance.reconcile_depth, 'video': maintenance.reconcile_videos, 'video_costs': maintenance.reconcile_video_costs,
                'login': maintenance.cleanup_login_attempts, 'exports': cleanup_exports,
                'board_table_reminders': board_table_reminders, 'board_saves': prune_board_saves, 'board_activity': prune_board_activity,
                'board_notifications': prune_board_notifications,
                'push': push_notifications, 'notifications': prune_notifications,
                'talktracks': process_talktracks,
                'flow_versions': prune_flow_versions, 'uploads': cleanup_uploads, 'agent_runs': resume_agent_runs,
                'db_connections': check_db_connections, 'image_sessions': cleanup_image_sessions}
    if getattr(settings, 'VEEVEE_MANAGED_PORTRAITS', False):
        handlers['portraits'] = maintain_portraits
        handlers['portrait_uploads'] = process_portrait_uploads
    return handlers


def tick(*, now=None, handlers=None, next_due=None):
    now = leases.now_ms() if now is None else now
    handlers = handlers or default_handlers()
    # Every process startup sweeps its current slot, even after the exact
    # slot time. Daily slots start at 03:17 UTC; other slots align to the epoch.
    periods = {'board_table_reminders': (3600000, 0), 'depth': (60000, 0), 'video': (900000, 0), 'video_costs': (900000, 450000), 'exports': (900000, 0),
               'image_sessions': (900000, 0), 'login': (86400000, (3*60+17)*60000), 'board_saves': (86400000, (3*60+17)*60000),
               'board_activity': (86400000, (3*60+17)*60000), 'board_notifications': (86400000, (3*60+17)*60000),
               'notifications': (86400000, (3*60+17)*60000),
               'flow_versions': (86400000, (3*60+17)*60000), 'uploads': (86400000, (3*60+17)*60000),
               'push': (5000, 0), 'agent_runs': (15000, 0), 'db_connections': (60000, 0),
               'portraits': (60000, 0), 'portrait_uploads': (3000, 0), 'talktracks': (5000, 0)}
    results = {}
    for name, (period, offset) in periods.items():
        if name not in handlers:
            continue
        # A long-lived caller passes next_due so a slot already claimed (or lost) this period is not
        # retried until the next aligned boundary; other callers claim every slot, as before.
        if next_due is not None and now < next_due.get(name, 0):
            continue
        # Stable keys prevent an unbounded accumulation of per-slot settings.
        # Expiry is the next aligned slot; a second replica in this slot loses.
        owner = str(uuid.uuid4())
        won = leases.claim(f'lease:scheduler:{name}', owner, now=now, ttl_ms=period-(now-offset)%period)
        if next_due is not None:
            next_due[name] = now + period - (now - offset) % period
        if won:
            try:
                results[name] = handlers[name]()
            except Exception:
                logger.exception('Maintenance task failed: %s', name)
                results[name] = {'ok': False}
    return results


def run(*, stop, interval=1):
    failures = 0
    next_due = {}
    while not stop.is_set():
        try:
            tick(next_due=next_due)
            failures = 0
        except Exception as error:      # lease claim or a dropped connection: survive, reconnect, try again
            failures += 1
            recover(error, failures, stop=stop, logger=logger, name='scheduler')
            continue
        stop.wait(interval)
