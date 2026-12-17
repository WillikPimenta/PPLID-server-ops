"""Release-local PostgreSQL migration runner with a durable automatic manifest."""
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
import threading
import time


def migration_manifest(executor):
    from django.db.migrations import Migration

    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    if any(backwards for _, backwards in plan):
        raise RuntimeError('Reverse migration plan refused')
    result = []
    safe = {'CreateModel', 'AddField', 'AlterField', 'RemoveField', 'DeleteModel', 'RenameField',
            'RenameModel', 'AlterModelTable', 'AlterModelOptions', 'AlterUniqueTogether',
            'AlterIndexTogether', 'AddIndex', 'RemoveIndex', 'AddConstraint', 'RemoveConstraint'}
    for migration, _ in plan:
        source = Path(importlib.import_module(type(migration).__module__).__file__)
        result.append({'name': migration.app_label + '.' + migration.name,
                       'sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                       'retrySafe': (migration.atomic and type(migration).apply is Migration.apply and all(
                           type(op).__name__ in safe and type(op).__module__.startswith('django.db.migrations.operations.')
                           for op in migration.operations))})
    return result


def compatible_remaining(previous, current):
    names = {item['name'] for item in current}
    return current == [item for item in previous if item['name'] in names]


def advisory_key(identity):
    # PostgreSQL advisory locks already live inside a database namespace.
    # Different network aliases of the same server must use the SAME key.
    namespace = ['PPLID-automatic-migrations-v1', identity[0]]
    return int.from_bytes(hashlib.sha256(json.dumps(namespace).encode()).digest()[:8], 'big', signed=True)


def database_binding(connection):
    fields = [str(connection.settings_dict.get(key, '')) for key in ('ENGINE', 'HOST', 'PORT', 'NAME')]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def database_snapshot(connection, executor):
    from deploy.bluegreen.migration_rehearsal import cluster_identity

    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database(), oid, extract(epoch FROM pg_postmaster_start_time())::text FROM pg_database WHERE datname=current_database()")
        identity = cursor.fetchone()
    return {
        'databaseIdentity': hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
        'databaseBinding': database_binding(connection),
        'clusterIdentity': cluster_identity(identity[2]),
        'appliedHistory': hashlib.sha256(json.dumps(sorted(executor.loader.applied_migrations)).encode()).hexdigest(),
    }


def main(spec):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from deploy.bluegreen.slot_worker import load_environment
    from deploy.bluegreen.store import atomic_json, read_json, utc
    release, runtime = Path(spec['release']), Path(spec['runtime'])
    backend = release / 'backend'
    options = spec['options']
    sys.path[:0] = [str(backend), str(release / 'automacoes')]
    os.chdir(backend)
    if spec.get('rehearsal'):
        from deploy.bluegreen.migration_rehearsal import rehearse
        return rehearse(runtime, spec)
    os.environ['PGCONNECT_TIMEOUT'] = str(options['connectSeconds'])
    load_environment(backend, runtime, environment=spec['environment'])
    os.environ['PGOPTIONS'] = f"-c lock_timeout={options['lockMilliseconds']} -c statement_timeout={options['statementMilliseconds']}"
    os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
    import django
    django.setup()
    from django.core.management import call_command, get_commands
    from django.db import connection, connections
    from django.db.migrations.executor import MigrationExecutor
    if connection.vendor != 'postgresql' or 'migrate_preserving_rbac' not in get_commands():
        raise RuntimeError('PostgreSQL and protected migration command required')
    connection.settings_dict['OPTIONS']['connect_timeout'] = options['connectSeconds']
    connection.settings_dict['OPTIONS']['options'] = os.environ['PGOPTIONS']
    receipt = runtime / 'migration.json'
    old = read_json(receipt) if receipt.exists() else None
    deadline = time.monotonic() + options['totalSeconds']
    stopped = threading.Event()
    try:
        connection.ensure_connection()
        executor = MigrationExecutor(connection)
        executor.loader.check_consistent_history(connection)
        manifest = migration_manifest(executor)
        binding = database_binding(connection)
        if spec.get('expectedDatabaseBinding') and spec['expectedDatabaseBinding'] != binding:
            raise RuntimeError('Database configuration changed after migration planning')
        if spec.get('planOnly'):
            call_command('makemigrations', check_changes=True, dry_run=True, interactive=False, verbosity=1)
            atomic_json(runtime / 'plan.json', {'migrations': manifest, 'sha': spec['sha'],
                                               **database_snapshot(connection, executor)})
            return
        if old and (old['sha'] != spec['sha'] or not compatible_remaining(old['migrations'], manifest)):
            raise RuntimeError('Migration plan or artifact changed; preserving evidence')
        if old and old['phase'] in ('applying', 'uncertain') and any(not item['retrySafe'] for item in manifest):
            raise RuntimeError('Uncertain data/non-atomic migration; automatic replay refused')
        with connection.cursor() as cursor:
            cursor.execute('SELECT current_database(), inet_server_addr()::text, inet_server_port()')
            key = advisory_key(cursor.fetchone())
        lock_deadline = min(deadline, time.monotonic() + options['advisorySeconds'])
        while True:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock(%s)', [key])
                if cursor.fetchone()[0]:
                    break
            if time.monotonic() >= lock_deadline:
                raise RuntimeError('Migration advisory lock timeout')
            time.sleep(.1)
        # Read again after acquiring the cross-environment database lock.
        executor_now = MigrationExecutor(connection)
        manifest_now = migration_manifest(executor_now)
        if not compatible_remaining(manifest, manifest_now):
            raise RuntimeError('Migration graph changed under lock')
        baseline = database_snapshot(connection, executor_now)
        expected = spec.get('expectedPlan') or {}
        if not old and expected.get('appliedHistory') and (
                manifest_now != expected['migrations'] or baseline != {key: expected[key] for key in baseline}):
            raise RuntimeError('Target database changed since migration planning')
        value = {'sha': spec['sha'], 'migrations': old['migrations'] if old else manifest,
                 'environment': spec['environment'], 'operator': __import__('getpass').getuser(),
                 'phase': 'prepared', 'updatedAt': utc(), 'attempts': old.get('attempts', 0) if old else 0}
        raw_connection = connection.connection

        def cancel_requested():
            while not stopped.wait(.1):
                if (runtime / 'cancel').exists():
                    raw_connection.cancel()
                    return
        threading.Thread(target=cancel_requested, daemon=True).start()
        for attempt in range(3):
            remaining = migration_manifest(MigrationExecutor(connection))
            if not remaining:
                value.update(phase='complete', remaining=[], updatedAt=utc())
                atomic_json(receipt, value)
                return
            value.update(phase='applying', remaining=remaining, updatedAt=utc(), attempts=value['attempts'] + 1)
            atomic_json(receipt, value)
            try:
                call_command('migrate_preserving_rbac', interactive=False)
            except Exception as error:
                code = getattr(error.__cause__, 'sqlstate', None) or getattr(error.__cause__, 'pgcode', None)
                value.update(phase='uncertain', sqlstate=code, updatedAt=utc())
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pid, backend_start, state, xact_start, wait_event_type FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND xact_start IS NOT NULL")
                        value['potentialBlockingSessions'] = [[str(item) for item in row] for row in cursor.fetchall()]
                except Exception:
                    value['potentialBlockingSessions'] = 'unavailable'
                atomic_json(receipt, value)
                if (code not in ('55P03', '40P01', '40001') or not all(item['retrySafe'] for item in remaining)
                        or attempt == 2 or time.monotonic() + (2, 5)[min(attempt, 1)] >= deadline):
                    # Only built-in transactional schema operations can prove
                    # rollback by observing an identical plan and history.
                    rollback_codes = {'55P03', '40P01', '40001', '57014', '23502', '23503', '23505', '23514'}
                    if (code in rollback_codes and connection.connection is raw_connection and not raw_connection.closed
                            and expected.get('appliedHistory') and remaining == expected['migrations']
                            and all(item['retrySafe'] for item in remaining)):
                        try:
                            after = MigrationExecutor(connection)
                            if (migration_manifest(after) == remaining and database_snapshot(connection, after) == baseline
                                    and connection.connection is raw_connection):
                                value.update(phase='unchanged', database=baseline)
                                atomic_json(receipt, value)
                        except Exception:
                            pass  # The durable uncertain receipt remains authoritative.
                    raise
                time.sleep((2, 5)[attempt])
        if not migration_manifest(MigrationExecutor(connection)):
            value.update(phase='complete', remaining=[], updatedAt=utc())
            atomic_json(receipt, value)
            return
        raise RuntimeError('Migration left pending work')
    finally:
        stopped.set()
        connections.close_all()  # Includes the session-scoped advisory lock.


if __name__ == '__main__':
    main(json.loads(Path(sys.argv[1]).read_text(encoding='utf-8')))
