"""Post-activation publication. Call only under the environment deploy lock."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.bluegreen.store import atomic_json, read_json, utc

PENDING = 'deploy concluído, notas pendentes'


def manifest_version(release, sha_full):
    release = Path(release)
    manifest = release / 'backend/private_portal_releases/prepared/portal-updates.json'
    if not manifest.is_file():
        manifest = release / 'frontend/dist/portal-updates.json'
    if manifest.stat().st_size > 5_000_000:
        raise ValueError('Manifesto maior que 5 MB')
    value = read_json(manifest)
    version = value.get('version')
    frontend = read_json(release / 'frontend/dist/version.json').get('version')
    # Preserve the literal frontend version; never replace it with a full SHA.
    if (not isinstance(version, str) or not re.fullmatch('[0-9a-f]{7,40}', version)
            or not re.fullmatch('[0-9a-f]{40}', sha_full) or not sha_full.startswith(version)
            or frontend != version):
        raise ValueError('Manifesto, frontend e commit implantado divergem')
    if value.get('schema_version') != 1 or not isinstance(value.get('items'), list):
        raise ValueError('Formato de manifesto inválido')
    meta = read_json(release / 'meta.json')
    if meta.get('built') is not True or meta.get('shaFull') != sha_full:
        raise ValueError('Artefato não corresponde ao commit ativo')
    return manifest, version


def publish(release, environment, root, sha_full, run_id='', *, verify=lambda: None):
    """Failure is durable and nonfatal to the deployment, including validation."""
    release, root = Path(release).resolve(), Path(root)
    status_path = root / 'portal-release.json'
    record = {'environment': environment, 'shaFull': sha_full, 'runId': run_id,
              'phase': 'pending', 'message': PENDING, 'updatedAt': utc()}
    log = root / 'logs/portal-release.log'
    if run_id:
        if not re.fullmatch('[A-Za-z0-9_-]{1,100}', run_id):
            raise ValueError('Invalid run ID')
        log = root / 'logs/runs' / run_id / 'portal-release.log'
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        atomic_json(status_path, record)
        verify()
        manifest, version = manifest_version(release, sha_full)
        record['version'] = version
        runtime = root / 'portal-release-runtime'
        runtime.mkdir(parents=True, exist_ok=True)
        python = release / 'backend/.venv/Scripts/python.exe'
        with log.open('ab') as output:
            result = subprocess.run([str(python), str(Path(__file__).with_name('portal_release_runner.py')),
                                     '--release', str(release), '--runtime', str(runtime),
                                     '--environment', environment, '--manifest', str(manifest),
                                     '--app-version', version], cwd=release / 'backend',
                                    stdout=output, stderr=subprocess.STDOUT, timeout=120,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0)
        if result.returncode:
            raise RuntimeError(f'publish_portal_release exit={result.returncode}')
        record.update(phase='published', message='Notas de atualização publicadas')
    except Exception as error:
        # Details stay in the operator log; do not expose database settings in API state.
        with log.open('a', encoding='utf-8') as output:
            output.write(f'[{utc()}] {PENDING}: {type(error).__name__}: {error}\n')
        record['errorType'] = type(error).__name__
    record['updatedAt'] = utc()
    atomic_json(status_path, record)
    print(record['message'])
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--environment', choices=('MAIN', 'DEV', 'HOM'), required=True)
    parser.add_argument('--sha-full', required=True)
    parser.add_argument('--run-id', default='')
    args = parser.parse_args()
    result = publish(args.release, args.environment, args.root, args.sha_full, args.run_id)
    return 0 if result['phase'] == 'published' else 1


if __name__ == '__main__':
    sys.exit(main())
