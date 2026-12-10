"""Copy media that lives only in the S3 bucket into the GCS bucket, under the same names (create-only).

Production moved from GCS to S3 while GCS was unavailable. Going back, the objects written to S3 meanwhile must exist
in GCS before GCS is the primary store again. Names are identical in both stores, so no database row changes.

The command inspects and counts by default; ``--execute`` writes. Either way S3 is only read, GCS objects are only ever
created (never replaced, never deleted), and each copy is verified by size, MD5 and CRC32C. The manifest (JSON lines)
records every object; running the command again resumes and, at cutover, copies what was written to S3 since.

Credentials come from the process environment only (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, and Google Application
Default Credentials); nothing is read from or written to disk by this command.

Examples:
    python manage.py copy_media_s3_to_gcs --manifest /tmp/dry.jsonl            # dry run of everything under the prefix
    python manage.py copy_media_s3_to_gcs --execute --manifest /tmp/copy.jsonl
    python manage.py copy_media_s3_to_gcs --execute --from-db --db-since 2026-12-09T14:00:00Z   # also rows' references
    python manage.py copy_media_s3_to_gcs --keys-file keys.txt                 # check/copy named keys only
"""
from datetime import datetime, timezone
import json
import os
import sys

from django.core.management.base import BaseCommand, CommandError

from apps.media import s3_to_gcs


def parse_time(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise CommandError(f'{value!r} is not an ISO time such as 2026-12-09T14:00:00Z')
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class Command(BaseCommand):
    help = 'Copy objects from the S3 media bucket into the GCS media bucket (create-only, verified, with a manifest).'

    def add_arguments(self, parser):
        parser.add_argument('--execute', action='store_true', help='Write to GCS. Without it nothing is written.')
        parser.add_argument('--s3-bucket', default=os.environ.get('AWS_S3_BUCKET_NAME', ''))
        parser.add_argument('--s3-region', default=os.environ.get('AWS_REGION', 'us-east-1'))
        parser.add_argument('--gcs-bucket', default=os.environ.get('GCP_MEDIA_BUCKET', ''))
        parser.add_argument('--prefix', default=os.environ.get('VEEVEE_MEDIA_PREFIX', ''),
                            help='The media prefix to copy (default VEEVEE_MEDIA_PREFIX).')
        parser.add_argument('--since', help='Only S3 objects modified at or after this ISO time (default: all).')
        parser.add_argument('--keys-file', help='Check and copy only the keys listed (one per line) instead of the prefix.')
        parser.add_argument('--from-db', action='store_true',
                            help='Also check every key referenced by database rows created since --db-since.')
        parser.add_argument('--db-since', default='2026-12-09T14:00:00Z')
        parser.add_argument('--workers', type=int, default=4)
        parser.add_argument('--limit', type=int, help='Stop after this many S3 objects (testing).')
        parser.add_argument('--manifest', help='Append one JSON line per object to this file.')
        parser.add_argument('--tempdir', help='Where objects are staged while being copied (default: system temp).')

    def handle(self, *args, **options):
        prefix = options['prefix']
        if not options['s3_bucket'] or not options['gcs_bucket']:
            raise CommandError('Both --s3-bucket and --gcs-bucket (or AWS_S3_BUCKET_NAME and GCP_MEDIA_BUCKET) are required.')
        if options['s3_bucket'] == options['gcs_bucket']:
            raise CommandError('The source and destination bucket are the same.')
        if not prefix and not options['keys_file']:
            raise CommandError('A media prefix is required (VEEVEE_MEDIA_PREFIX or --prefix): copying a whole bucket is not supported.')
        if prefix and (not prefix.endswith('/') or prefix.startswith('/')):
            raise CommandError('The media prefix must be relative and end with /.')
        from google.cloud import storage
        import boto3
        from botocore.config import Config
        s3 = boto3.client('s3', region_name=options['s3_region'], config=Config(
            connect_timeout=10, read_timeout=60, retries={'max_attempts': 5}, signature_version='s3v4'))
        gcs = storage.Client(project=os.environ.get('GCP_PROJECT_ID')).bucket(options['gcs_bucket'])
        manifest = open(options['manifest'], 'a', encoding='utf-8') if options['manifest'] else None
        if manifest:
            os.chmod(options['manifest'], 0o600)
        try:
            copier = s3_to_gcs.Copier(s3, options['s3_bucket'], gcs, prefix=prefix, manifest=manifest,
                                      execute=options['execute'], workers=options['workers'], tempdir=options['tempdir'])
            self.run(copier, options)
        finally:
            if manifest:
                manifest.close()

    def run(self, copier, options):
        since = parse_time(options['since']) if options['since'] else None
        keys = []
        if options['keys_file']:
            with open(options['keys_file'], encoding='utf-8') as handle:
                keys = [key for key in map(s3_to_gcs.parse_key_line, handle) if key]
        if options['from_db']:
            cutoff = int(parse_time(options['db_since']).timestamp() * 1000)
            keys += s3_to_gcs.referenced_keys(cutoff, os.environ.get('GCP_MEDIA_CDN_URL', ''))
        keys = sorted(set(keys))
        failures = 0
        if not options['keys_file']:
            for record in copier.run(copier.list_objects(since=since, limit=options['limit'])):
                failures += self.report(record)
        if keys:
            self.stdout.write(f'Checking {len(keys)} referenced keys')
            for key in keys:
                failures += self.report(copier.reconcile_key(key))
        summary = copier.summary()
        self.stdout.write(json.dumps(summary, sort_keys=True))
        problems = copier.totals.get(s3_to_gcs.FAILED, {}).get('objects', 0) + copier.totals.get(s3_to_gcs.CONFLICT, {}).get('objects', 0)
        if problems:
            raise CommandError(f'{problems} objects failed or conflicted; see the manifest.')

    def report(self, record):
        bad = record['status'] in (s3_to_gcs.FAILED, s3_to_gcs.CONFLICT)
        if bad:
            print(f"{record['status']}: {record['key']}: {record.get('error', '')}", file=sys.stderr)
        return int(bad)
