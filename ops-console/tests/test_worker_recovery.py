import json
import hashlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import server_worker_recovery as worker
import server_ops
import ops_store


@pytest.fixture
def console(tmp_path, monkeypatch):
    config = {'DEV': {'enabled': True, 'deployStrategy': 'blueGreen', 'blueGreen': {
        'workerRecovery': {'enabled': True, 'intervalSeconds': 30}}}}
    directory = tmp_path / 'deploy/DEV/bluegreen'
    directory.mkdir(parents=True)
    (directory / 'worker-update.json').write_text(json.dumps({'id': 'transaction', 'phase': 'blocked'}))
    monkeypatch.setattr(server_ops, 'get_base_dir', lambda config: tmp_path)
    monkeypatch.setattr(server_ops, 'get_ops_store_db_path', lambda base: tmp_path / 'events.db')
    real_lock = worker.environment_lock
    namespace = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    monkeypatch.setattr(worker, 'environment_lock',
                        lambda name, root: real_lock(name + '-' + namespace, root))
    snapshot = {'observed': {'unit:one': 10}, 'blockers': [{'code': 'guardian_missing', 'instanceId': 'old'}],
                'fromInstanceId': 'old'}
    monkeypatch.setattr(worker, 'diagnose', lambda *args, **kwargs: snapshot)
    return config, directory, snapshot, tmp_path / 'events.db'


def test_default_off_collects_without_reconciliation(console, monkeypatch):
    config, directory, snapshot, db = console
    config['DEV']['blueGreen'].pop('workerRecovery')
    monkeypatch.setattr(worker, 'run_reconcile', lambda *args: pytest.fail('Opt-in required'))
    worker.tick(config, 'DEV', now=100)
    status = json.loads((directory / 'worker-recovery-monitor.json').read_text())
    assert status['enabled'] is False and status['nextAttemptAt'] is None


def test_restart_deduplicates_escalation_and_resolution(console, monkeypatch):
    config, directory, snapshot, db = console
    calls = []
    monkeypatch.setattr(worker, 'run_reconcile', lambda *args: calls.append(1) or {'outcome': 'pending'})
    worker.tick(config, 'DEV', now=100)
    worker.tick(config, 'DEV', now=200)
    worker.tick(config, 'DEV', now=1900)
    with ops_store.get_connection(db) as conn:
        events = conn.execute('SELECT severity FROM monitor_events ORDER BY id').fetchall()
    assert [e['severity'] for e in events] == ['warn', 'critical']
    # Simulate a crash after the atomic DB transition but before JSON publication.
    (directory / 'worker-recovery-monitor.json').unlink()
    worker.tick(config, 'DEV', now=1950)
    with ops_store.get_connection(db) as conn:
        assert conn.execute('SELECT count(*) FROM monitor_events').fetchone()[0] == 2
    snapshot['blockers'] = []
    worker.tick(config, 'DEV', now=2000)
    worker.tick(config, 'DEV', now=2100)
    with ops_store.get_connection(db) as conn:
        assert conn.execute("SELECT count(*) FROM monitor_events WHERE severity='info'").fetchone()[0] == 1
    status = json.loads((directory / 'worker-recovery-monitor.json').read_text())
    assert status['observed']['unit:one'] == 10
    assert status['nextAttemptAt'] == 2130


def test_main_never_resolves_paths(monkeypatch):
    monkeypatch.setattr(server_ops, 'get_base_dir', lambda *args: pytest.fail('MAIN accessed'))
    worker.tick({'MAIN': {'enabled': True}}, 'MAIN')
    with pytest.raises(ValueError, match='restricted'):
        worker.run_reconcile({}, 'MAIN')


def test_lock_busy_is_a_deferred_attempt(console, monkeypatch):
    config, directory, snapshot, db = console
    monkeypatch.setattr(worker.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(
        returncode=1, stdout=json.dumps({'ok': False, 'error': 'Deploy lock busy'})))
    assert worker.run_reconcile(config, 'DEV') == {'outcome': 'deferred', 'reason': 'lock_busy'}


def test_event_and_transition_rollback_together(tmp_path):
    db = tmp_path / 'events.db'
    ops_store.init_store(db)
    alert = {'key': 'guardian_missing:old', 'severity': 'warn', 'title': 'Workers: witness missing'}
    ops_store.sync_worker_alerts('DEV', 'old', [alert], db_path=db)
    with ops_store.get_connection(db) as conn:
        conn.execute("CREATE TRIGGER fail_event BEFORE INSERT ON monitor_events BEGIN SELECT RAISE(ABORT,'injected'); END")
        conn.commit()
    with pytest.raises(Exception, match='injected'):
        ops_store.sync_worker_alerts('DEV', 'old', [{**alert, 'severity': 'critical'}], db_path=db)
    with ops_store.get_connection(db) as conn:
        assert conn.execute('SELECT severity FROM worker_alert_state').fetchone()[0] == 'warn'
        conn.execute('DROP TRIGGER fail_event')
        conn.commit()
    assert len(ops_store.sync_worker_alerts('DEV', 'old', [{**alert, 'severity': 'critical'}], db_path=db)) == 1
    assert ops_store.sync_worker_alerts('DEV', 'old', [{**alert, 'severity': 'critical'}], db_path=db) == []


def test_public_status_is_additive_and_redacted(console, monkeypatch):
    config, directory, snapshot, db = console
    (directory / 'state.json').write_text(json.dumps({'slots': {}, 'phase': 'idle'}))
    # Actual diagnostic inspector, not the monitor's test stub.
    (directory / 'worker-update.json').write_text(json.dumps({'phase': 'blocked', 'snapshotBlob': 'secret',
        'robots': ['production'], 'resumed': [], 'lastError': None}))
    result = server_ops.bluegreen_status(config, 'DEV')
    assert 'workerDrain' in result and 'observed' not in result['workerDrain']
    assert 'secret' not in json.dumps(result)


def test_two_console_instances_do_not_run_same_environment_concurrently(console, monkeypatch):
    config, directory, snapshot, db = console
    entered, release = threading.Event(), threading.Event()
    calls = []
    def reconcile(*args):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return {'outcome': 'pending'}
    monkeypatch.setattr(worker, 'run_reconcile', reconcile)
    thread = threading.Thread(target=worker.tick, args=(config, 'DEV'))
    thread.start()
    try:
        assert entered.wait(3)
        start = time.monotonic()
        worker.tick(config, 'DEV')
        assert time.monotonic() - start < 1
        assert calls == [1]
    finally:
        release.set()
        thread.join(5)


def test_console_start_is_idempotent_and_shutdown_only_stops_scheduling(monkeypatch):
    seen = {'DEV': threading.Event(), 'HOM': threading.Event()}
    def tick(config, environment): seen[environment].set()
    monkeypatch.setattr(worker, 'tick', tick)
    worker.start({})
    try:
        assert all(event.wait(3) for event in seen.values())
        original = list(worker._threads)
        worker.start({})
        assert worker._threads == original
        assert len(original) == 2
    finally:
        worker.stop()
    assert not any(t.is_alive() for t in original)
