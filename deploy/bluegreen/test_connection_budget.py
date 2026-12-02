"""Isolated checks: no installed release, PostgreSQL or running process touched."""
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from deploy.bluegreen.connection_budget import connection_budget
from deploy.bluegreen.slot_worker import WebApplication, check_database, load_environment


class BudgetTests(unittest.TestCase):
    def budget(self, **overrides):
        return {'databaseConnectionBudget': {
            'maxConnections': 120, 'reservedConnections': 5,
            'aliasesPerWebThread': 2, 'backgroundConnections': 15,
            'maintenanceConnections': 3, **overrides}}

    def test_two_slots_aliases_health_and_background(self):
        result = connection_budget(self.budget(), 16)
        self.assertEqual(result['webConnections'], 88)
        self.assertEqual(result['requiredConnections'], 111)
        self.assertEqual(result['remainingConnections'], 9)

    def test_insufficient_capacity_refused(self):
        with self.assertRaisesRegex(ValueError, '111 > 110'):
            connection_budget(self.budget(maxConnections=110), 16)

    def test_no_invented_limit(self):
        self.assertEqual(connection_budget({}, 16)['configured'], False)

    def test_incomplete_invalid_or_boolean_budget_refused(self):
        for raw in ({}, [], {'maxConnections': 100}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                connection_budget({'databaseConnectionBudget': raw}, 16)
        with self.assertRaises(ValueError):
            connection_budget(self.budget(backgroundConnections=True), 16)


class WebConnectionTests(unittest.TestCase):
    def wrapped(self, application, cleanup):
        return WebApplication(application, {}, threading.Event(), threading.Event(), lambda: None, cleanup)

    def test_snapshot_overrides_long_persistence_only_for_web(self):
        import environ
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            root = Path(tmp)
            (root / '.env').write_text('POSTGRES_CONN_MAX_AGE=600\n', encoding='utf-8')
            load_environment(root, root)
            self.assertEqual(os.environ['POSTGRES_CONN_MAX_AGE'], '0')
            environ.Env.read_env(root / 'backend.env', overwrite=True)
            self.assertEqual(os.environ['POSTGRES_CONN_MAX_AGE'], '0')
            load_environment(root, root, web_only=False)
            self.assertEqual(os.environ['POSTGRES_CONN_MAX_AGE'], '600')

    def test_stream_closes_before_connections_and_only_once(self):
        events = []
        def stream():
            try:
                yield b'first'
                yield b'second'
            finally:
                events.append('stream closed')
        app = self.wrapped(lambda e, s: stream(), lambda: events.append('connections closed'))
        response = app({}, lambda *args: None)
        self.assertEqual(next(response), b'first')
        self.assertEqual(events, [])
        response.close()
        response.close()
        self.assertEqual(events, ['stream closed', 'connections closed'])
        self.assertEqual(app.active, 0)

    def test_close_before_first_iteration(self):
        closed = []
        app = self.wrapped(lambda e, s: [b'ok'], lambda: closed.append(True))
        response = app({}, lambda *args: None)
        response.close()
        self.assertEqual(closed, [True])
        self.assertEqual(app.active, 0)

    def test_app_and_stream_errors_release_connections(self):
        for stream_error in (False, True):
            with self.subTest(stream_error=stream_error):
                closed = []
                def application(e, s):
                    def stream():
                        raise RuntimeError('stream')
                        yield b'unreachable'
                    if stream_error:
                        return stream()
                    raise RuntimeError('application')
                app = self.wrapped(application, lambda: closed.append(True))
                with self.assertRaises(RuntimeError):
                    list(app({}, lambda *args: None))
                self.assertEqual(closed, [True])
                self.assertEqual(app.active, 0)

    def test_actual_django_aliases_close_in_each_request_thread(self):
        # SQLite verifies Django's actual per-thread alias wrappers; no server
        # DB credentials/settings are loaded. PostgreSQL capacity needs a lab.
        from django.conf import settings
        if settings.configured:
            self.skipTest('Run this module separately to isolate Django settings')
        settings.configure(DATABASES={
            name: {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}
            for name in ('default', 'shared_cache')})
        import django
        django.setup()
        from django.db import connections
        events, errors = [], []
        lock = threading.Lock()
        def request():
            try:
                def application(e, s):
                    for alias in connections:
                        with connections[alias].cursor() as cursor:
                            cursor.execute('SELECT 1')
                    return [b'ok']
                app = self.wrapped(application, connections.close_all)
                self.assertEqual(list(app({}, lambda *args: None)), [b'ok'])
                for alias in connections:
                    self.assertIsNone(connections[alias].connection)
                with lock:
                    events.append(app.active)
            except BaseException as exc:
                with lock:
                    errors.append(exc)
        with tempfile.TemporaryDirectory() as tmp:
            original = {alias: connections.databases[alias]['NAME'] for alias in connections}
            try:
                for alias in connections:
                    connections.databases[alias]['NAME'] = str(Path(tmp) / (alias + '.sqlite3'))
                threads = [threading.Thread(target=request) for _ in range(4)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
                self.assertFalse(any(thread.is_alive() for thread in threads))
                self.assertEqual(errors, [])
                self.assertEqual(events, [0] * 4)
            finally:
                for alias, name in original.items():
                    connections.databases[alias]['NAME'] = name

    def test_readiness_error_closes_all_aliases(self):
        from django import db
        broken = Mock()
        broken.cursor.side_effect = RuntimeError('DB unavailable')
        aliases = Mock()
        with patch.object(db, 'connection', broken), patch.object(db, 'connections', aliases), patch.object(db, 'close_old_connections'):
            with self.assertRaisesRegex(RuntimeError, 'DB unavailable'):
                check_database()
        aliases.close_all.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
