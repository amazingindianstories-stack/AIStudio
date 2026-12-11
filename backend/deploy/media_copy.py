"""Run ``manage.py copy_media_s3_to_gcs`` with a service's own credentials, from a service shell or ``railway run``.

    railway ssh --service green-django-generation -- python -m deploy.media_copy --manifest /tmp/copy.jsonl
    railway run --service green-django-generation -- python -m deploy.media_copy --execute --manifest ~/copy.jsonl

It builds the environment exactly as ``deploy.entrypoint`` does for the generation worker (the service variables
translated and allowlisted, the Google service account written to a private temporary file) and removes that file
when the command ends. Credentials stay in this process's memory and that file; nothing is printed. Arguments are
passed to the command unchanged, so it inspects only unless ``--execute`` is given.
"""
import os
import shutil
import sys
from pathlib import Path

from . import entrypoint, legacy_config


def build_environment(env):
    """The translated service environment, with the directory that holds its credential files (for removal)."""
    if legacy_config.present(env):
        env = legacy_config.translate('generation', env)
    env = entrypoint.prepare_environment(env)
    adc = env.get('GOOGLE_APPLICATION_CREDENTIALS')
    return env, (str(Path(adc).parent) if adc else None)


def main(argv):
    env, private_directory = build_environment(dict(os.environ))
    if not env.get('AWS_S3_BUCKET_NAME') or not env.get('GOOGLE_APPLICATION_CREDENTIALS'):
        raise SystemExit('The service has no S3 bucket and Google service account: run this against a Green service '
                         'with VEEVEE_MEDIA_S3 set.')
    os.environ.clear()
    os.environ.update(env)
    try:
        import django
        django.setup()
        from django.core.management import execute_from_command_line
        execute_from_command_line(['manage.py', 'copy_media_s3_to_gcs', *argv[1:]])
    finally:
        if private_directory:
            shutil.rmtree(private_directory, ignore_errors=True)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
