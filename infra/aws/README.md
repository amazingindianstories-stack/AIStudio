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

1. Set `VEEVEE_MEDIA_S3=fallback` on every service and redeploy: new media goes to GCS, and objects written while S3
   was primary are still read from S3 by the same names. Uploads in flight at the switch must be retried.
2. Copy the prefix into GCS with the same names, never overwriting: a Storage Transfer Service job from
   `s3://ais-film-platform-media` limited to the prefix, with overwrite set to never, or
   `gcloud storage rsync --recursive --no-clobber s3://ais-film-platform-media/<prefix> gs://aistudio-media-bucket/<prefix>`
   after a `--dry-run`. No database row changes and no new IDs: keys are unchanged.
3. Compare object counts and sizes under the prefix in both buckets, then unset `VEEVEE_MEDIA_S3` and the AWS
   variables and redeploy. Leave the S3 objects in place until GCS has served them for a while.
