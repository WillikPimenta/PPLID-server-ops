"""Opt-in real portal command + private PostgreSQL lab. No machine config is read."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import venv

OPS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(OPS))
from deploy.portal_release import publish


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--lab', type=Path, required=True)
    parser.add_argument('--built-dist', type=Path, help='Reuse a previous lab Vite build of this same commit')
    args = parser.parse_args()
    source, lab = args.source.resolve(), args.lab.resolve()
    if lab.exists():
        raise RuntimeError('Use a new empty lab path')
    if not lab.is_relative_to(OPS / '.local'):
        raise RuntimeError('Lab must stay inside this workspace .local directory')
    lab.mkdir(parents=True)
    report = {'startedAt': datetime.now(timezone.utc).isoformat(), 'source': str(source),
              'scope': 'Real Vite build, real Ops publication hook and portal command, private PostgreSQL; no application deploy',
              'cases': []}
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    def run(command, *, cwd=None, env=None, name='setup', timeout=180):
        with (lab / (name + '.log')).open('ab') as output:
            result = subprocess.run(list(map(str, command)), cwd=cwd, env=env,
                                    stdout=output, stderr=subprocess.STDOUT, timeout=timeout,
                                    creationflags=flags)
        if result.returncode:
            raise RuntimeError(f'{name} failed (exit {result.returncode}); inspect {lab / (name + ".log")}')
    def git(*args):
        return subprocess.check_output(['git', '-C', str(source), *args], creationflags=flags).decode().strip()
    before = git('status', '--porcelain', '--untracked-files=no')
    commit = git('rev-parse', 'FETCH_HEAD')
    # Only use the commit whose portal command was inspected, never dirty source files.
    report['sourceCommit'] = commit
    report['sourceBranch'] = 'feat/notas-atualizacao-20261208 (fetched commit)'
    archive = lab / 'portal-source.tar'
    run(['git', '-C', source, 'archive', '--format=tar', '--output', archive, commit,
         'backend/apps/__init__.py', 'backend/apps/portal_notifications', 'backend/manage.py', 'frontend',
         'backend/apps/access/__init__.py', 'backend/apps/access/registry.py', 'backend/apps/access/portal_route_registry.py'])
    snapshot = lab / 'source'
    snapshot.mkdir()
    with tarfile.open(archive) as stream:
        stream.extractall(snapshot, filter='data')
    frontend = snapshot / 'frontend'
    # Reuse installed packages without installing/upgrading anything in the user's checkout.
    def ps_quote(value):
        return "'" + str(value).replace("'", "''") + "'"
    run(['powershell.exe', '-NoProfile', '-Command',
         'New-Item -ItemType Junction -Path ' + ps_quote(frontend / 'node_modules')
         + ' -Target ' + ps_quote(source / 'frontend/node_modules') + ' | Out-Null'], name='node-junction')
    environment = dict(os.environ)
    environment['VITE_APP_VERSION'] = commit[:8]
    environment['VITE_BACKEND_PROXY_TARGET'] = 'http://127.0.0.1:1'
    if args.built_dist:
        built = args.built_dist.resolve()
        if not built.is_relative_to(OPS / '.local'):
            raise RuntimeError('Only a prior workspace lab build can be reused')
        shutil.copytree(built, frontend / 'dist')
        report['reusedBuild'] = str(built)
    else:
        run(['node', frontend / 'node_modules/vite/bin/vite.js', 'build'], cwd=frontend,
            env=environment, name='frontend-build', timeout=240)
    manifest_path = frontend / 'dist/portal-updates.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest['version'] != commit[:8]:
        raise RuntimeError('Build belongs to a different source commit/version')
    report.update(manifestVersion=manifest['version'], manifestItems=len(manifest['items']),
                  manifestSha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest())
    print(json.dumps({'build': 'success', 'version': manifest['version'], 'notes': len(manifest['items'])}), flush=True)
    if not 0 < len(manifest['items']) <= 50:
        raise RuntimeError('This lab requires one to fifty existing editorial notes')

    pg = Path('C:/Program Files/PostgreSQL/14/bin')
    data = lab / 'postgres-data'
    with socket.socket() as stream:
        stream.bind(('127.0.0.1', 0))
        port = stream.getsockname()[1]
    report['database'] = {'host': '127.0.0.1', 'port': port, 'name': 'portal_release_lab', 'privateCluster': True}
    run([pg / 'initdb.exe', '-D', data, '-U', 'portal_release_lab', '-A', 'trust', '--locale=C', '-E', 'UTF8', '--no-sync'], name='postgres-init')
    started = False
    def start():
        nonlocal started
        run([pg / 'pg_ctl.exe', '-D', data, '-l', lab / 'postgres.log', '-o', f'-h 127.0.0.1 -p {port}', '-w', 'start'], name='postgres-start')
        started = True
    def stop():
        nonlocal started
        run([pg / 'pg_ctl.exe', '-D', data, '-m', 'fast', '-w', 'stop'], name='postgres-stop')
        started = False
    try:
        start()
        import psycopg
        dsn = {'host': '127.0.0.1', 'port': port, 'user': 'portal_release_lab', 'dbname': 'postgres',
               'connect_timeout': 3, 'sslmode': 'disable', 'gssencmode': 'disable'}
        with psycopg.connect(**dsn, autocommit=True) as db:
            db.execute('CREATE DATABASE portal_release_lab')
        dsn['dbname'] = 'portal_release_lab'
        release = lab / 'deploy/HOM/releases' / commit[:8]
        release.mkdir(parents=True)
        backend = release / 'backend'
        shutil.copytree(snapshot / 'backend', backend)
        (release / 'frontend').mkdir()
        shutil.copytree(frontend / 'dist', release / 'frontend/dist')
        venv.EnvBuilder(system_site_packages=True, with_pip=False).create(backend / '.venv')
        (backend / 'config').mkdir()
        (backend / 'config/__init__.py').touch()
        # Restricted lab settings: real notification app/models/migrations/command only.
        # No production settings module, .env or database aliases are imported.
        (backend / 'config/settings.py').write_text(
            "import os\nSECRET_KEY='portal-release-lab-only'\nDEBUG=False\nUSE_TZ=True\n"
            "DEFAULT_AUTO_FIELD='django.db.models.BigAutoField'\n"
            "INSTALLED_APPS=['django.contrib.auth','django.contrib.contenttypes','apps.portal_notifications']\n"
            "DATABASES={'default':{'ENGINE':'django.db.backends.postgresql','NAME':os.environ['POSTGRES_DB'],"
            "'HOST':os.environ['POSTGRES_HOST'],'PORT':os.environ['POSTGRES_PORT'],'USER':os.environ['POSTGRES_USER'],"
            "'OPTIONS':{'connect_timeout':3}}}\n", encoding='utf-8')
        env_text = f'POSTGRES_HOST=127.0.0.1\nPOSTGRES_PORT={port}\nPOSTGRES_USER=portal_release_lab\nPOSTGRES_DB=portal_release_lab\nPPLID_ENVIRONMENT=HOM\n'
        (backend / '.env').write_text(env_text, encoding='utf-8')
        (release / 'meta.json').write_text(json.dumps({'built': True, 'sha': commit[:8], 'shaFull': commit}), encoding='utf-8')
        child_env = dict(os.environ)
        child_env.update(POSTGRES_HOST='127.0.0.1', POSTGRES_PORT=str(port), POSTGRES_USER='portal_release_lab',
                         POSTGRES_DB='portal_release_lab', DJANGO_SETTINGS_MODULE='config.settings', PPLID_WEB_ONLY='1',
                         BI_SYNC_SCHEDULER_AUTOSTART='False')
        python = backend / '.venv/Scripts/python.exe'
        run([python, backend / 'manage.py', 'migrate', '--noinput', '--skip-checks'], cwd=backend, env=child_env, name='migrations')
        root = lab / 'deploy/HOM'
        def counts():
            with psycopg.connect(**dsn) as db:
                return {table: db.execute('SELECT count(*) FROM ' + table).fetchone()[0] for table in (
                    'portal_notifications_portalrelease', 'portal_notifications_portalreleaseentry',
                    'portal_notifications_portalreleasedeployment', 'portal_notifications_portalreleaseread')}
        def attempt(name, env='HOM'):
            began = time.monotonic()
            result = publish(release, env, root, commit, name)
            row = {'case': name, 'phase': result['phase'], 'message': result['message'],
                   'durationSeconds': round(time.monotonic() - began, 3), 'counts': counts() if started else None}
            report['cases'].append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
            return result
        baseline = counts()
        report['baseline'] = baseline
        assert all(value == 0 for value in baseline.values())
        assert attempt('first-publication')['phase'] == 'published'
        first = counts()
        assert first['portal_notifications_portalrelease'] == 1
        assert first['portal_notifications_portalreleaseentry'] == len(manifest['items'])
        assert first['portal_notifications_portalreleasedeployment'] == 1
        # A real receipt must survive redeployment/republication.
        with psycopg.connect(**dsn) as db:
            user_id = db.execute("INSERT INTO auth_user(password,is_superuser,username,first_name,last_name,email,is_staff,is_active,date_joined) VALUES ('!',false,'lab-reader','','','',false,true,now()) RETURNING id").fetchone()[0]
            release_id = db.execute('SELECT id FROM portal_notifications_portalrelease').fetchone()[0]
            db.execute('INSERT INTO portal_notifications_portalreleaseread(release_id,user_id,read_at) VALUES (%s,%s,now())', (release_id, user_id))
        after_read = counts()
        assert attempt('repeat-publication')['phase'] == 'published'
        assert counts() == after_read
        # Only the newly created private PostgreSQL cluster is stopped.
        stop()
        assert attempt('database-unavailable')['phase'] == 'pending'
        start()
        assert attempt('retry-without-deploy')['phase'] == 'published'
        assert counts() == after_read
        with psycopg.connect(**dsn) as db:
            associations = db.execute('SELECT environment,frontend_version,available_release_id FROM portal_notifications_portalreleasedeployment').fetchall()
            assert len(associations) == 1 and associations[0][:2] == ('hom', manifest['version'])
            assert associations[0][2] == release_id
            assert db.execute("SELECT count(*) FROM portal_notifications_portalrelease WHERE environment IN ('main','dev')").fetchone()[0] == 0
        report['versionAndEnvironmentVerified'] = True
        report['readerReceiptPreserved'] = True
        report['manifestUnchanged'] = hashlib.sha256((release / 'frontend/dist/portal-updates.json').read_bytes()).hexdigest() == report['manifestSha256']
        assert report['manifestUnchanged']
        report['result'] = 'passed'
    except BaseException as error:
        report.update(result='failed', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        if started:
            stop()
        report['postgresStopped'] = not started
        report['sourceTrackedChangesPreserved'] = git('status', '--porcelain', '--untracked-files=no') == before
        report['finishedAt'] = datetime.now(timezone.utc).isoformat()
        (lab / 'report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + '\n', encoding='utf-8')
        print(f'Report: {lab / "report.json"}', flush=True)


if __name__ == '__main__':
    main()
