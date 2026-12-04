"""Real local PostgreSQL + Windows Job Objects. Never reads machine.config."""
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
import venv

import pytest

from deploy.bluegreen import migration_process


@pytest.fixture(scope='module')
def postgres(tmp_path_factory):
    pg = Path('C:/Program Files/PostgreSQL/14/bin')
    if not (pg / 'initdb.exe').is_file():
        pytest.skip('Local PostgreSQL 14 binaries are required')
    psycopg = pytest.importorskip('psycopg')
    root = tmp_path_factory.mktemp('postgres-exclusive')
    with socket.socket() as stream:
        stream.bind(('127.0.0.1', 0))
        port = stream.getsockname()[1]
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    def command(*args):
        output_path = root / 'commands.log'
        # PostgreSQL's background processes can inherit pipe handles on
        # Windows; file output keeps communicate() from waiting on the server.
        with output_path.open('ab') as output:
            result = subprocess.run([str(pg / args[0]), *map(str, args[1:])], stdout=output,
                                    stderr=subprocess.STDOUT, timeout=40, creationflags=flags)
        assert result.returncode == 0, output_path.read_text(errors='replace')
    command('initdb.exe', '-D', root / 'data', '-U', 'automatic_test', '-A', 'trust', '--locale=C', '-E', 'UTF8', '--no-sync')
    command('pg_ctl.exe', '-D', root / 'data', '-l', root / 'postgres.log', '-o', f'-h 127.0.0.1 -p {port}', '-w', 'start')
    try:
        yield {'host': '127.0.0.1', 'port': port, 'user': 'automatic_test', 'dbname': 'postgres',
               'connect_timeout': 5, 'sslmode': 'disable', 'gssencmode': 'disable'}
    finally:
        command('pg_ctl.exe', '-D', root / 'data', '-m', 'fast', '-w', 'stop')


@pytest.fixture
def release(tmp_path, postgres):
    import psycopg
    name = 'automatic_' + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    with psycopg.connect(**postgres, autocommit=True) as db:
        db.execute('CREATE DATABASE ' + name)
    dsn = {**postgres, 'dbname': name}
    target = tmp_path / 'release'
    backend = target / 'backend'
    migrations = backend / 'lab/migrations'
    commands = backend / 'lab/management/commands'
    for folder in (migrations, commands, backend / 'config'):
        folder.mkdir(parents=True)
        cursor = folder
        while cursor != backend:
            (cursor / '__init__.py').touch()
            cursor = cursor.parent
    (backend / '.env').write_text('', encoding='utf-8')
    (backend / 'config/settings.py').write_text(
        "SECRET_KEY='synthetic-only'\nINSTALLED_APPS=['lab']\nDEFAULT_AUTO_FIELD='django.db.models.AutoField'\n"
        + "DATABASES={'default':{'ENGINE':'django.db.backends.postgresql','NAME':" + repr(name)
        + ",'USER':'automatic_test','HOST':'127.0.0.1','PORT':" + repr(str(postgres['port'])) + ",'OPTIONS':{}}}\n", encoding='utf-8')
    # This miniature application isolates runner/DDL behavior. Real application
    # RBAC preservation remains covered by its own command tests.
    (commands / 'migrate_preserving_rbac.py').write_text('from django.core.management.commands.migrate import Command\n')
    (backend / 'lab/models.py').write_text('from django.db import models\nclass Item(models.Model):\n    id=models.AutoField(primary_key=True)\n')
    (migrations / '0001_initial.py').write_text(
        "from django.db import migrations,models\nclass Migration(migrations.Migration):\n"
        "    initial=True\n    dependencies=[]\n    operations=[migrations.CreateModel(name='Item',fields=[('id',models.AutoField(primary_key=True,serialize=False))])]\n")
    venv.EnvBuilder(with_pip=False, system_site_packages=True).create(backend / '.venv')
    manager = SimpleNamespace(config=SimpleNamespace(bg={'migrations': {'advisorySeconds': 1}},
        release=lambda sha: target, environment='DEV'))
    yield manager, tmp_path / 'runtime', dsn, migrations


def test_real_ddl_automatic_and_repeated_operation_does_not_repeat(release):
    import psycopg
    manager, runtime, dsn, _ = release
    assert len(migration_process.run(manager, 'a' * 8, runtime, plan_only=True)['migrations']) == 1
    assert migration_process.run(manager, 'a' * 8, runtime)['phase'] == 'complete'
    with psycopg.connect(**dsn) as db:
        db.execute('INSERT INTO lab_item DEFAULT VALUES')
    assert migration_process.run(manager, 'a' * 8, runtime)['phase'] == 'complete'
    with psycopg.connect(**dsn) as db:
        assert db.execute('SELECT count(*) FROM lab_item').fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM django_migrations WHERE app='lab'").fetchone()[0] == 1


def test_database_binding_mismatch_refuses_ddl(release):
    import psycopg
    from deploy.bluegreen.store import atomic_json, read_json
    manager, runtime, dsn, _ = release
    migration_process.run(manager, '6' * 8, runtime, plan_only=True)
    path = runtime / 'plan.json'
    plan = read_json(path)
    plan['databaseBinding'] = '0' * 64
    atomic_json(path, plan)
    with pytest.raises(RuntimeError, match='Automatic migration failed'):
        migration_process.run(manager, '6' * 8, runtime)
    with psycopg.connect(**dsn) as db:
        assert db.execute("SELECT to_regclass('public.lab_item')").fetchone()[0] is None


def test_other_migrator_holds_advisory_lock_then_retry_succeeds(release):
    import psycopg
    from deploy.bluegreen.automatic_migrations import advisory_key
    manager, runtime, dsn, _ = release
    with psycopg.connect(**dsn, autocommit=True) as blocker:
        identity = blocker.execute('SELECT current_database(), inet_server_addr()::text, inet_server_port()').fetchone()
        blocker.execute('SELECT pg_advisory_lock(%s)', [advisory_key(identity)])
        with pytest.raises(RuntimeError, match='Automatic migration failed'):
            migration_process.run(manager, 'b' * 8, runtime)
        blocker.execute('SELECT pg_advisory_unlock(%s)', [advisory_key(identity)])
    assert migration_process.run(manager, 'b' * 8, runtime)['phase'] == 'complete'


def test_committed_migration_with_lost_process_ack_reuses_receipt(release):
    from deploy.bluegreen.store import atomic_json, read_json
    manager, runtime, _, _ = release
    migration_process.run(manager, 'e' * 8, runtime)
    marker = runtime / 'process.json'
    saved = read_json(marker)
    saved['phase'] = 'launching'
    atomic_json(marker, saved)
    assert migration_process.run(manager, 'e' * 8, runtime)['phase'] == 'complete'
    assert read_json(marker)['process'] == saved['process']


def test_statement_timeout_and_uncertain_sql_are_not_replayed(release):
    from deploy.bluegreen.store import read_json
    manager, runtime, _, migrations = release
    migration_process.run(manager, 'f' * 8, runtime)
    (migrations / '0002_slow.py').write_text(
        "from django.db import migrations\nclass Migration(migrations.Migration):\n"
        "    dependencies=[('lab','0001_initial')]\n    operations=[migrations.RunSQL('SELECT pg_sleep(5)')]\n")
    manager.config.bg['migrations'].update(statementMilliseconds=100, totalSeconds=20)
    runtime = runtime.parent / 'sql-timeout'
    for _ in range(2):
        with pytest.raises(RuntimeError, match='Automatic migration failed'):
            migration_process.run(manager, '1' * 8, runtime)
    assert read_json(runtime / 'migration.json')['phase'] == 'uncertain'
    assert read_json(runtime / 'migration.json')['attempts'] == 1


def test_python_migration_budget_terminates_its_own_job_object(release):
    from deploy.bluegreen.store import read_json
    import psycopg
    manager, runtime, dsn, migrations = release
    migration_process.run(manager, '2' * 8, runtime)
    (migrations / '0002_python.py').write_text(
        "from django.db import migrations\nimport time\ndef slow(apps,editor):\n    time.sleep(60)\n"
        "class Migration(migrations.Migration):\n    dependencies=[('lab','0001_initial')]\n    operations=[migrations.RunPython(slow)]\n")
    manager.config.bg['migrations'].update(totalSeconds=4)
    runtime = runtime.parent / 'python-timeout'
    with pytest.raises(TimeoutError):
        migration_process.run(manager, '3' * 8, runtime)
    assert read_json(runtime / 'process.json')['phase'] == 'timeout'
    with psycopg.connect(**dsn) as db:
        assert db.execute("SELECT count(*) FROM django_migrations WHERE name='0002_python'").fetchone()[0] == 0


def test_partial_nonatomic_migration_is_preserved_without_replay(release):
    import psycopg
    from deploy.bluegreen.store import read_json
    manager, runtime, dsn, migrations = release
    migration_process.run(manager, '4' * 8, runtime)
    (migrations / '0002_partial.py').write_text(
        "from django.db import migrations\nclass Migration(migrations.Migration):\n    atomic=False\n"
        "    dependencies=[('lab','0001_initial')]\n    operations=[migrations.RunSQL('CREATE TABLE partial_effect (id integer)'),migrations.RunSQL('SELECT 1/0')]\n")
    runtime = runtime.parent / 'partial-runtime'
    for _ in range(2):
        with pytest.raises(RuntimeError, match='Automatic migration failed'):
            migration_process.run(manager, '5' * 8, runtime)
    assert read_json(runtime / 'migration.json')['attempts'] == 1
    with psycopg.connect(**dsn) as db:
        assert db.execute("SELECT to_regclass('public.partial_effect')").fetchone()[0] == 'partial_effect'
        assert db.execute("SELECT count(*) FROM django_migrations WHERE name='0002_partial'").fetchone()[0] == 0


def test_sql_lock_failure_is_bounded_and_recoverable(release):
    import psycopg
    manager, runtime, dsn, migrations = release
    migration_process.run(manager, 'c' * 8, runtime)
    (migrations / '0002_field.py').write_text(
        "from django.db import migrations,models\nclass Migration(migrations.Migration):\n"
        "    dependencies=[('lab','0001_initial')]\n    operations=[migrations.AddField(model_name='item',name='value',field=models.IntegerField(default=0))]\n")
    runtime = runtime.parent / 'second-runtime'
    manager.config.bg['migrations'].update(lockMilliseconds=100, totalSeconds=20)
    with psycopg.connect(**dsn) as blocker:
        blocker.execute('LOCK TABLE lab_item IN ACCESS SHARE MODE')
        with pytest.raises(RuntimeError, match='Automatic migration failed'):
            migration_process.run(manager, 'd' * 8, runtime)
    assert migration_process.run(manager, 'd' * 8, runtime)['phase'] == 'complete'
    with psycopg.connect(**dsn) as db:
        assert db.execute('SELECT value FROM lab_item').fetchall() == []


def test_real_application_queue_probes_with_postgresql(postgres, tmp_path):
    application = Path(__file__).resolve().parents[4] / '.worktrees/app-automatic-deploy'
    if not (application / 'backend/config/settings_supervisor_tests.py').is_file():
        pytest.skip('Paired application worktree required')
    ops = Path(__file__).resolve().parents[2]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(application / 'backend'), str(application / 'automacoes'), str(ops), str(ops / 'lib')]),
        DJANGO_SETTINGS_MODULE='config.settings_supervisor_tests', PPLID_WEB_ONLY='1',
        PPLID_OPS_TEST_ROOT=str(ops), BI_SYNC_SCHEDULER_AUTOSTART='False')
    database = {'default': {'ENGINE': 'django.db.backends.postgresql', 'HOST': '127.0.0.1',
        'PORT': str(postgres['port']), 'NAME': 'postgres', 'USER': 'automatic_test',
        'OPTIONS': {'connect_timeout': 5, 'sslmode': 'disable'},
        'TEST': {'NAME': 'test_automatic_application'}}}
    script = ('from django.conf import settings\nsettings.DATABASES=' + repr(database)
        + '\nimport django\ndjango.setup()\nfrom django.core.management import call_command\n'
        + "call_command('test','apps.common.tests.test_queue_orphan_probe','apps.common.tests.test_worker_queue_cancel','apps.access.tests.test_deploy_rbac_preservation',interactive=False,verbosity=1)\n")
    result = subprocess.run([sys.executable, '-c', script], cwd=application / 'backend', env=env,
        capture_output=True, text=True, timeout=300, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    (tmp_path / 'application-queue-tests.log').write_text(result.stdout + result.stderr, encoding='utf-8')
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-5000:]
