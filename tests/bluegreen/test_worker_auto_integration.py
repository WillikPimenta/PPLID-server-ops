"""DEV-only isolated proxy, SQLite, CLI and console recovery with real processes."""
import json
import errno
import time
from pathlib import Path

import pytest

from deploy.bluegreen.config import Config
from deploy.bluegreen.store import atomic_json, read_json, environment_lock
from deploy.bluegreen.supervisor_control import RemoteService
from deploy.bluegreen.worker_update import WorkerUpdate
from deploy.bluegreen.worker_recovery import reconcile_once
from test_worker_update_integration import install_services
from test_worker_drain import until


@pytest.fixture
def dev_lab(laboratory, monkeypatch):
    config, manager, root = laboratory
    # Reconfigure the synthetic fixture before creating any release or process.
    local = {'DEV': root['MAIN'], 'bindHost': '127.0.0.1'}
    local['DEV']['blueGreen']['workerRecovery'] = {'enabled': True, 'intervalSeconds': 30}
    config.__dict__.update(Config(config.base, local, 'DEV').__dict__)
    env_path = config.base / 'local-env.json'
    atomic_json(env_path, local)
    atomic_json(config.base / 'machine.config.json', {'baseDir': str(config.base), 'envConfigPath': str(env_path)})
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops-console'))
    import server_worker_recovery as console
    monkeypatch.setattr(console.server_ops, 'get_base_dir', lambda _: config.base)
    monkeypatch.setattr(console.server_ops, 'get_ops_store_db_path', lambda _: config.base / 'events.db')
    return config, manager, local, console


def test_console_finishes_existing_transaction_and_retains_long_work(dev_lab, make_release, monkeypatch):
    config, manager, local, console = dev_lab
    first, second = make_release(config, 'a'), make_release(config, 'b')
    old_backend, new_backend = install_services(config, first), install_services(config, second)
    manager.prepare(first)
    manager.activate()
    (old_backend / 'synthetic-hold').touch()
    old = manager.workers_start(first)
    until((old_backend / 'synthetic-busy').exists)
    client = RemoteService('robots', path=config.directory / 'supervisor-control.json', environment='DEV')
    assert client.start('production')[0]
    original_update = manager.update_workers
    def short_worker_wait(*args, **kwargs):
        config.timeouts['commandSeconds'] = .2
        return original_update(*args, **kwargs)
    monkeypatch.setattr(manager, 'update_workers', short_worker_wait)
    try:
        with pytest.raises(RuntimeError, match='Successor accepting'):
            manager.promote(second)
        target = read_json(config.directory / 'background.json')
        before = manager.read()
        started = time.monotonic()
        console.tick(local, 'DEV')
        assert time.monotonic() - started < 10
        assert not (old_backend / 'synthetic-completed').exists()
        assert client.start('prioridades_nh')[0]
        # Holding the deploy mutex defers the automatic pass, without starting another CLI transaction.
        with environment_lock('DEV', config.root):
            assert console.run_reconcile(local, 'DEV')['reason'] == 'lock_busy'
        (old_backend / 'synthetic-finish').touch()
        until(lambda: Path(old['stoppedFile']).exists())
        console.tick(local, 'DEV')
        console.tick(local, 'DEV')  # Restart/repeat uses the same journal and IDs.
        assert read_json(config.directory / 'worker-update.json')['phase'] == 'complete'
        assert read_json(config.directory / 'background.json')['instanceId'] == target['instanceId']
        after = manager.read()
        for key in ('slots', 'active', 'proxy', 'phase', 'intent'):
            assert after.get(key) == before.get(key)
        assert 'backgroundUpdateError' not in after
        assert (new_backend / 'robot-starts').read_text().splitlines() == ['production', 'prioridades_nh']
    finally:
        (old_backend / 'synthetic-finish').touch()
        config.timeouts['commandSeconds'] = 10
        manager.workers_stop()


def test_automatic_pass_retries_unready_candidate_and_recovers_publication_interrupt(dev_lab, make_release, monkeypatch):
    config, manager, local, console = dev_lab
    first, second = make_release(config, 'c'), make_release(config, 'd')
    old_backend, new_backend = install_services(config, first), install_services(config, second)
    manager.prepare(first)
    manager.activate()
    (old_backend / 'synthetic-hold').touch()
    manager.workers_start(first)
    until((old_backend / 'synthetic-busy').exists)
    apps = new_backend / 'samplejobs/apps.py'
    apps.write_text(apps.read_text() + '''
            if not Path('allow-start').exists():
                raise RuntimeError('synthetic startup failure')
''')
    try:
        with pytest.raises(RuntimeError, match='supervisor exited'):
            manager.promote(second)
        config.timeouts['commandSeconds'] = .2
        with environment_lock('DEV', config.root):
            assert reconcile_once(manager)['outcome'] == 'pending'
        assert not (new_backend / 'synthetic-ticks').exists()
        (new_backend / 'allow-start').touch()
        original = WorkerUpdate.save
        failed = False
        def interrupted(self, value, step=None):
            nonlocal failed
            original(self, value, step)
            if step == 'overlap-transferring' and not failed:
                failed = True
                raise OSError(errno.EINTR, 'interrupted publication')
        with monkeypatch.context() as patches:
            patches.setattr(WorkerUpdate, 'save', interrupted)
            with environment_lock('DEV', config.root):
                assert reconcile_once(manager)['outcome'] == 'pending'
        # The next automatic attempt reuses the staged generation and durable IDs.
        value = read_json(config.directory / 'worker-update.json')
        staged = value['targetInstanceId']
        (old_backend / 'synthetic-finish').touch()
        for attempt in range(10):
            console.tick(local, 'DEV')
            if read_json(config.directory / 'worker-update.json')['phase'] == 'complete':
                break
            time.sleep(.2)
        assert read_json(config.directory / 'worker-update.json')['phase'] == 'complete'
        assert read_json(config.directory / 'background.json')['instanceId'] == staged
        assert (new_backend / 'synthetic-starts').read_text().splitlines() == ['start', 'start', 'start']
    finally:
        (old_backend / 'synthetic-finish').touch()
        config.timeouts['commandSeconds'] = 10
        manager.workers_stop()


def test_dead_guardian_alerts_without_restarting_witness_or_signalling_work(dev_lab, make_release):
    import psutil
    from deploy.bluegreen.worker_diagnostics import public_snapshot
    config, manager, local, console = dev_lab
    sha = make_release(config, 'e')
    backend = install_services(config, sha)
    (backend / 'synthetic-hold').touch()
    record = manager.workers_start(sha)
    until((backend / 'synthetic-busy').exists)
    try:
        witness = psutil.Process(record['guardian']['pid'])
        assert witness.create_time() == record['guardian']['created']
        witness.terminate()  # Exact saved identity, isolated witness only.
        witness.wait(timeout=5)
        console.tick(local, 'DEV')
        snapshot = public_snapshot(config.directory)
        assert any(b['code'] == 'guardian_missing' for b in snapshot['blockers'])
        assert not (backend / 'synthetic-completed').exists()
        assert read_json(config.directory / 'background.json')['guardian'] == record['guardian']
        assert not Path(record['accountingFile']).exists()
        import ops_store
        with ops_store.get_connection(config.base / 'events.db') as conn:
            assert conn.execute('SELECT count(*) FROM monitor_events').fetchone()[0] == 1
    finally:
        (backend / 'synthetic-finish').touch()
        config.timeouts['commandSeconds'] = 10
        manager.workers_stop()
