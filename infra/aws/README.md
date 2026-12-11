# S3 media store (GCS outage fallback)

`ais-film-platform-media` (us-east-1) is Veevee's pre-GCS media bucket. Its top-level folders (`avatars/`,
`generations/`, `references/`, `settings/`, `storyboards/`, `thumbs/`) still hold the objects copied to GCS on
2026-07-23 under the same canonical keys. When GCS is unavailable, the Green services can use this bucket as the media
store through one Railway service variable switch read by `backend/deploy/legacy_config.py`.

## The switch

Set on every Green service (`green-django-api`, `-generation`, `-export`, `-mcp`, `-agent`, `-scheduler`):

| Variable | Value |
| --- | --- |
| `VEEVEE_MEDIA_S3` | `primary` (S3 is the media store) or `fallback` (GCS is the store; S3 serves what GCS lacks) |
| `VEEVEE_MEDIA_S3_BUCKET` | `ais-film-platform-media` |
| `VEEVEE_MEDIA_S3_REGION` | `us-east-1` (the default) |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | an IAM key limited by `media-bucket-iam-policy.json` |

Unset `VEEVEE_MEDIA_S3`, and media is GCS exactly as before: the key pair stays out of Django, so unsetting is the
rollback. A service with the switch on but no bucket, region, key pair or media prefix refuses to start.

Every write goes under `VEEVEE_MEDIA_PREFIX`, the same namespace as GCS, so writes never touch the bucket's older
objects and an object written here has the name it would have had in GCS. Reads try the canonical key first, so
pre-2026-07-23 assets are served from their original objects; assets created on GCS since then are unavailable while
S3 is primary.

## Bucket setup

- `media-bucket-iam-policy.json`: replace `VEEVEE_MEDIA_PREFIX` in the write statement with the prefix value (it ends
  in `/`). Reads cover the whole bucket; writes and deletes only the prefix. `s3:ListBucket` makes a missing object
  answer 404 (not 403), which the read fallback and the Status page need.
- `media-bucket-cors.json`: `aws s3api put-bucket-cors --bucket ais-film-platform-media --cors-configuration
  file://infra/aws/media-bucket-cors.json`. Browsers PUT uploads straight to presigned URLs and read signed URLs.

Browser reference uploads on S3 are one presigned PUT of the whole file (`uploadProtocol: single-put`, at most 5 GB)
instead of the GCS resumable session; an interrupted upload restarts from the beginning. The presigned PUT signs
the declared `Content-Length` and `If-None-Match: *` (sized and create-only, like the GCS session's `size` and
`if_generation_match=0`), so its URL takes only that many bytes and cannot overwrite a verified upload; the CORS rules
must allow `If-None-Match`. The URL and its upload session last one hour (GCS sessions last 24 hours). Export
archives are built by the export worker and work on S3; the legacy external export worker's resumable session does not.

Known limits, accepted for the fallback:

- A presigned S3 upload URL cannot be revoked. After cancelling an upload, an authenticated user can PUT the declared
  size to the same key under the prefix again within the URL's hour, leaving an object no upload row tracks.
- An S3 browser upload session lasts one hour, the same as its presigned URL, so a single PUT that runs past the hour
  (for example a 1.8 GB video reference on a ~3 Mbps uplink, about 80 minutes) is rejected at finalize with
  `UPLOAD_EXPIRED`. If the expiry sweep cancels the session mid-transfer, the late PUT can leave an untracked object
  under the prefix. Workaround: upload large references from a faster connection while S3 is primary.

## Back to GCS

GCS is the primary store again with S3 kept as a read-only fallback: `VEEVEE_MEDIA_S3=fallback` on every service. Object
names are identical in both stores (`PrefixedStorage`), so the move changes no database row and creates no new IDs.

1. **Copy** what lives only in S3 into the GCS bucket at the same names, while production keeps running on S3:

   ```
   railway run --service green-django-generation -- python -m deploy.media_copy --manifest copy-dry.jsonl            # inspect only
   railway run --service green-django-generation -- python -m deploy.media_copy --execute --manifest copy.jsonl
   ```

   `deploy.media_copy` builds the service's own environment (credentials stay in memory and one private temporary file,
   removed afterwards) and runs `manage.py copy_media_s3_to_gcs` (`backend/apps/media/s3_to_gcs.py`). The copy only reads
   S3, only creates GCS objects (an existing object is never replaced and a different one is reported as a conflict),
   verifies each object's size, MD5 and CRC32C against the bytes it read, and appends one JSON line per object to the
   manifest. It is resumable and idempotent: run it again to copy what was written since (`--since <ISO time>` limits the
   S3 listing). `--from-db` (run where the database is reachable, e.g. `railway ssh`) also checks every key referenced by
   rows created since `--db-since` (default 2026-12-09T14:00:00Z) and copies it from whichever S3 name holds it.
2. **Switch** every service (workers first, API last) to `VEEVEE_MEDIA_S3=fallback`; new media is written to GCS, an object
   GCS lacks is read from S3 by the same name, and an unreachable S3 fails fast (3 s connect, 8 s read, one retry, then a
   30 s pause) instead of stalling every miss. The S3 bucket is never written or deleted through the fallback. An
   upload begun on S3 (a one-hour presigned PUT) finalizes against the fallback and is cancelled without a GCS call.
   While the API is still S3-primary, media that already-switched workers wrote to GCS returns 404 through it (S3 as
   primary has no GCS fallback), so switch the API right after the workers to keep that window short.
3. **Delta copy** once the last service has switched, to catch objects the S3-primary services wrote during the rollout,
   then repeat it after the one-hour presigned-upload window following the last service switch has passed: bytes for a
   presigned PUT the S3-primary API issued can land in S3 until then. Repeat until a dry-run pass (no `--execute`)
   reports no `would_copy` or `failed` objects.
4. Before unsetting `VEEVEE_MEDIA_S3` (removing the S3 fallback), repeat the delta copy again until a dry-run pass (no
   `--execute`) reports no `would_copy` or `failed` objects. Unset `VEEVEE_MEDIA_S3` and the AWS variables only after
   GCS has served everything for a while, and leave the S3 objects in place. Rolling back to S3
   (`VEEVEE_MEDIA_S3=primary`) does not show objects written to GCS since the switch: S3 as primary has no GCS fallback.
