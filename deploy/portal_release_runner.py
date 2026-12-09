"""Runs exclusively with the deployed release's Python and environment."""
import argparse
import os
from pathlib import Path
import runpy
import sys


def main():
    parser = argparse.ArgumentParser()
    for name in ('release', 'runtime', 'environment', 'manifest', 'app-version'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    release, runtime = Path(args.release), Path(args.runtime)
    backend = release / 'backend'
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from deploy.bluegreen.slot_worker import load_environment
    # Same shared .env and bootstrap snapshot as the destination web process.
    load_environment(backend, runtime, environment=args.environment)
    os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
    os.environ['PPLID_ENVIRONMENT'] = args.environment
    os.chdir(backend)
    sys.path[:0] = [str(backend), str(release / 'automacoes')]
    sys.argv = [str(backend / 'manage.py'), 'publish_portal_release', '--manifest', args.manifest,
                '--environment', args.environment, '--app-version', args.app_version, '--skip-checks']
    runpy.run_path(str(backend / 'manage.py'), run_name='__main__')


if __name__ == '__main__':
    main()
