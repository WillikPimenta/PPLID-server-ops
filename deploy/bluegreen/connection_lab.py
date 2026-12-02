"""Disposable PostgreSQL proof for web connection release; never uses app config.

Run with a Python containing Django/psycopg and installed PostgreSQL binaries.
Creates its own trust-auth database on a random loopback port under .local and
stops only that instance. Keeps logs/report for inspection.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import socket
import subprocess
import threading


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--postgres-bin', type=Path, required=True)
    args = parser.parse_args()
    workspace = Path(__file__).resolve().parents[2]
    root = workspace / '.local' / ('connections-lab-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    root.mkdir(parents=True)
    data = root / 'data'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    report = {'port': port, 'directory': str(root), 'stopped': False}
    started = False
    with (root / 'commands.log').open('wb') as log:
        def run(command):
            subprocess.run([str(value) for value in command], check=True,
                           stdout=log, stderr=subprocess.STDOUT,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=90)
        try:
            run([args.postgres_bin / 'initdb.exe', '-D', data, '-U', 'lab', '-A', 'trust', '--no-locale', '--no-sync', '-E', 'UTF8'])
            run([args.postgres_bin / 'pg_ctl.exe', '-D', data, '-l', root / 'postgres.log',
                 '-o', f'-h 127.0.0.1 -p {port} -c max_connections=60', '-w', 'start'])
            started = True
            from django.conf import settings
            settings.configure(DATABASES={alias: {
                'ENGINE': 'django.db.backends.postgresql', 'NAME': 'postgres',
                'USER': 'lab', 'HOST': '127.0.0.1', 'PORT': str(port),
                # Prove explicit response cleanup even with persistent aliases.
                'CONN_MAX_AGE': 600,
                'OPTIONS': {'application_name': 'pplid-disposable-' + alias}}
                for alias in ('default', 'shared_cache')})
            import django
            django.setup()
            from django.db import connections
            import psycopg
            from deploy.bluegreen.slot_worker import WebApplication, check_database
            entered = threading.Barrier(17, timeout=20)
            release = threading.Event()
            def application(environ, start_response):
                for alias in connections:
                    with connections[alias].cursor() as cursor:
                        cursor.execute('SELECT 1')
                        cursor.fetchone()
                entered.wait()
                if not release.wait(20):
                    raise RuntimeError('Isolated connection probe timed out')
                return [b'ok']
            app = WebApplication(application, {}, threading.Event(), threading.Event(), lambda: None, connections.close_all)
            def request():
                assert list(app({}, lambda *args: None)) == [b'ok']
                assert all(connections[alias].connection is None for alias in connections)
            with psycopg.connect(host='127.0.0.1', port=port, dbname='postgres', user='lab', autocommit=True) as monitor:
                def count():
                    return monitor.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE 'pplid-disposable-%'").fetchone()[0]
                with ThreadPoolExecutor(max_workers=16) as executor:
                    futures = [executor.submit(request) for _ in range(16)]
                    try:
                        entered.wait()
                        report['connectionsDuring16RequestsTwoAliases'] = count()
                        assert report['connectionsDuring16RequestsTwoAliases'] == 32
                    finally:
                        release.set()
                    for future in futures:
                        future.result(timeout=20)
                report['connectionsAfterResponses'] = count()
                assert report['connectionsAfterResponses'] == 0
                check_database()
                report['connectionsAfterReadiness'] = count()
                assert report['connectionsAfterReadiness'] == 0
                assert app.active == 0
            report['passed'] = True
        finally:
            if started or (data / 'postmaster.pid').exists():
                run([args.postgres_bin / 'pg_ctl.exe', '-D', data, '-m', 'fast', '-w', 'stop'])
                report['stopped'] = not (data / 'postmaster.pid').exists()
            (root / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
            print(json.dumps(report), flush=True)


if __name__ == '__main__':
    main()
