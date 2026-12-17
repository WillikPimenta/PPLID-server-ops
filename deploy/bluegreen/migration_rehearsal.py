"""Run the protected migrator on a private clone of a sanitized template."""

from contextlib import contextmanager
import os
import re
import secrets

from .store import atomic_json, utc


def settings(config):
    migrations = config.bg.get('migrations', {})
    supplied = migrations.get('rehearsal')
    if type(migrations.get('requireRehearsal', False)) is not bool:
        raise ValueError('requireRehearsal must be a boolean')
    if supplied is None and migrations.get('requireRehearsal') is not True:
        return None
    if not isinstance(supplied, dict) or set(supplied) - {'port', 'user', 'template', 'passwordEnv'}:
        raise ValueError('Configure a sanitized PostgreSQL template for the migration rehearsal')
    port, user, template = (supplied.get(key) for key in ('port', 'user', 'template'))
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Invalid PostgreSQL rehearsal port')
    for value in (user, template):
        if not isinstance(value, str) or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', value):
            raise ValueError('Invalid PostgreSQL rehearsal role or template name')
    if template in ('postgres', 'template0', 'template1') or template.startswith('pplid_rehearsal_'):
        raise ValueError('Use a dedicated sanitized PostgreSQL rehearsal template')
    password_env = supplied.get('passwordEnv')
    if password_env is not None and (not isinstance(password_env, str)
                                    or not re.fullmatch(r'PPLID_REHEARSAL_[A-Z0-9_]+', password_env)):
        raise ValueError('Invalid PostgreSQL rehearsal password variable')
    return dict(supplied)


def cluster_identity(started_at):
    import hashlib
    return hashlib.sha256(started_at.encode()).hexdigest()


@contextmanager
def clone(runtime, spec):
    import psycopg
    from psycopg import sql

    cfg = spec['rehearsal']
    password = os.environ.get(cfg['passwordEnv']) if cfg.get('passwordEnv') else None
    if cfg.get('passwordEnv') and not password:
        raise RuntimeError('PostgreSQL rehearsal password is unavailable')
    # Use explicit connection parameters, with no ambient libpq service or TLS
    # fallback. The clone server is an isolated local PostgreSQL instance.
    dsn = dict(host='127.0.0.1', port=cfg['port'], user=cfg['user'], password=password or '',
               connect_timeout=spec['options']['connectSeconds'], sslmode='disable', gssencmode='disable',
               options=f"-c statement_timeout={spec['options']['statementMilliseconds']}")
    database = 'pplid_rehearsal_' + secrets.token_hex(12)
    with psycopg.connect(**dsn, dbname='postgres', autocommit=True) as admin:
        started = admin.execute("SELECT extract(epoch FROM pg_postmaster_start_time())::text").fetchone()[0]
        identity = cluster_identity(started)
        if identity in spec['excludedClusters']:
            raise RuntimeError('The rehearsal must use a separate PostgreSQL cluster')
        evidence = runtime / 'clone.json'
        atomic_json(evidence, {'database': database, 'clusterIdentity': identity, 'phase': 'creating', 'at': utc()})
        admin.execute(sql.SQL('CREATE DATABASE {} TEMPLATE {}').format(
            sql.Identifier(database), sql.Identifier(cfg['template'])))
        try:
            atomic_json(evidence, {'database': database, 'clusterIdentity': identity, 'phase': 'created', 'at': utc()})
            yield dsn, database
        finally:
            admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(database)))
            atomic_json(evidence, {'database': database, 'clusterIdentity': identity, 'phase': 'removed', 'at': utc()})


def rehearse(runtime, spec):
    """Run in a separate child using only its cloned database and isolated settings."""
    from .automatic_migrations import database_snapshot, migration_manifest
    from .store import atomic_json, utc

    with clone(runtime, spec) as (dsn, database):
        # The PPLID settings loader resolves release paths to MAIN by default.
        # An explicit isolated profile avoids loading the shared environment.
        os.environ.update(PPLID_ENVIRONMENT='REHEARSAL', PPLID_WEB_ONLY='1',
                          BI_SYNC_SCHEDULER_AUTOSTART='False', POSTGRES_HOST=dsn['host'],
                          POSTGRES_PORT=str(dsn['port']), POSTGRES_DB=database,
                          POSTGRES_USER=dsn['user'], POSTGRES_PASSWORD=dsn['password'])
        from importlib import import_module
        import django
        from django.conf import settings as django_settings

        original = import_module('config.settings')
        values = {key: getattr(original, key) for key in dir(original) if key.isupper()}
        values.update(DATABASES={'default': {
            'ENGINE': 'django.db.backends.postgresql', 'NAME': database, 'HOST': dsn['host'],
            'PORT': dsn['port'], 'USER': dsn['user'], 'PASSWORD': dsn['password'],
            'OPTIONS': {key: dsn[key] for key in ('connect_timeout', 'sslmode', 'gssencmode', 'options')},
        }}, DATABASE_ROUTERS=[], CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
        django_settings.configure(**values)
        try:
            django.setup()
            from django.core.management import call_command
            from django.db import connection
            from django.db.migrations.executor import MigrationExecutor

            executor = MigrationExecutor(connection)
            executor.loader.check_consistent_history(connection)
            history = database_snapshot(connection, executor)['appliedHistory']
            if history != spec['expectedPlan']['appliedHistory'] or migration_manifest(executor) != spec['expectedPlan']['migrations']:
                raise RuntimeError('Rehearsal template migration history differs from the target database')
            call_command('migrate_preserving_rbac', interactive=False)
            if migration_manifest(MigrationExecutor(connection)):
                raise RuntimeError('Migration rehearsal left pending work')
        finally:
            from django.db import connections
            connections.close_all()
    atomic_json(runtime / 'migration.json', {'sha': spec['sha'], 'phase': 'complete',
                'plan': spec['expectedPlan'], 'updatedAt': utc()})
