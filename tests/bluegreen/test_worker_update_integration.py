"""Real proxy, supervisor processes, DPAPI RPC and cooperative robot leases."""
from deploy.bluegreen.caddy import request
from deploy.bluegreen.store import read_json
from deploy.bluegreen.supervisor_control import RemoteService
from test_background import install_synthetic_jobs
import time
import pytest
from deploy.bluegreen.worker_update import WorkerUpdate
from test_worker_drain import until


def install_services(config, sha):
    backend = install_synthetic_jobs(config, sha)
    services = config.release(sha) / 'automacoes/app/services'
    services.mkdir()
    (services / '__init__.py').write_text('')
    (services / 'automatic_start.py').write_text('''from pathlib import Path
def start_background(*args, **kwargs):
    Path('broad-autostart-called').touch()
''')
    apps = backend / 'samplejobs/apps.py'
    apps.write_text(apps.read_text() + '''
            from app.services.automatic_start import start_background
            start_background(None)
''')
    (backend / 'apps/automacoes/services.py').write_text('''import threading, time
from pathlib import Path
from app.core import worker_drain as drain
class Manager:
    def __init__(self):
        self.active = set()
        self.log_lock = threading.Lock()
    def robot_configs(self):
        return {'production': {'auto_start': False, 'interval': 60},
                'prioridades_nh': {'auto_start': True, 'interval': 90},
                'brflow_presence': {'auto_start': True}}
    def status(self):
        return {mode: {'running': mode in self.active, 'runtime': {}}
                for mode in self.robot_configs()}
    def start(self, mode, **kwargs):
        if mode in self.active:
            return [True, 'already running']
        lease = drain.current().reserve('robot:' + mode, unique=True)
        self.active.add(mode)
        with Path('robot-starts').open('a') as stream:
            stream.write(mode + '\\n')
        def work():
            try:
                while not drain.requested(): time.sleep(.02)
                time.sleep(.15)
                with self.log_lock:
                    with Path('robot-completed').open('a') as stream:
                        stream.write(mode + '\\n')
            finally:
                self.active.discard(mode)
                lease.close()
        threading.Thread(target=work, daemon=True).start()
        return [True, 'started']
manager = Manager()
def get_robot_manager(): return manager
''')
    return backend


def test_real_rotation_resumes_active_robots_and_web_rollback_keeps_new_generation(laboratory, make_release):
    config, manager, _ = laboratory
    first, second = make_release(config, 'a'), make_release(config, 'b')
    old_backend, new_backend = install_services(config, first), install_services(config, second)
    manager.prepare(first)
    manager.activate()
    old = manager.workers_start(first)
    client = RemoteService('robots', path=config.directory / 'supervisor-control.json', environment='MAIN')
    assert client.start('production')[0]
    assert client.start('prioridades_nh')[0]
    state = manager.promote(second)
    current = read_json(config.directory / 'background.json')
    assert state['slots'][state['active']]['sha'] == second
    assert current['sha'] == second and current['instanceId'] != old['instanceId']
    assert read_json(config.directory / 'worker-update.json')['phase'] == 'complete'
    assert set((old_backend / 'robot-completed').read_text().splitlines()) == {'production', 'prioridades_nh'}
    assert (new_backend / 'robot-starts').read_text().splitlines() == ['prioridades_nh', 'production']
    assert not (new_backend / 'broad-autostart-called').exists()
    assert not client.status()['brflow_presence']['running']
    assert request('http://127.0.0.1:' + str(config.backend_port) + '/')['sha'] == second
    state = manager.rollback(first)
    assert state['slots'][state['active']]['sha'] == first
    assert read_json(config.directory / 'background.json')['instanceId'] == current['instanceId']
    assert (new_backend / 'robot-starts').read_text().splitlines() == ['prioridades_nh', 'production']
    manager.workers_stop()
    assert set((new_backend / 'robot-completed').read_text().splitlines()) == {'production', 'prioridades_nh'}
    manager.shutdown()


def test_successor_waits_for_long_old_job_and_recovery_never_duplicates(laboratory, make_release):
    config, manager, _ = laboratory
    first, second = make_release(config, 'a'), make_release(config, 'b')
    old_backend, new_backend = install_services(config, first), install_services(config, second)
    (old_backend / 'synthetic-hold').touch()
    old = manager.workers_start(first)
    client = RemoteService('robots', path=config.directory / 'supervisor-control.json', environment=config.environment)
    assert client.start('production')[0]
    until((old_backend / 'synthetic-busy').exists)
    transaction = WorkerUpdate(manager)
    config.timeouts['commandSeconds'] = .4
    try:
        with pytest.raises(RuntimeError, match='still draining'):
            transaction.rotate(second)
        target = read_json(config.directory / 'background.json')
        assert target['instanceId'] == old['instanceId']
        assert not (new_backend / 'robot-starts').exists()
        assert not (old_backend / 'synthetic-completed').exists()
        assert not (new_backend / 'synthetic-ticks').exists()  # One scheduler owner until old tick exits.
        (old_backend / 'synthetic-finish').touch()
        config.timeouts['commandSeconds'] = 10
        assert transaction.rotate(second)['phase'] == 'complete'
        assert transaction.rotate(second)['phase'] == 'complete'
        assert (new_backend / 'robot-starts').read_text().splitlines() == ['production']
        assert read_json(config.directory / 'background.json')['instanceId'] != old['instanceId']
        assert (old_backend / 'synthetic-completed').exists()
        until((new_backend / 'synthetic-ticks').exists)
    finally:
        (old_backend / 'synthetic-finish').touch()
        config.timeouts['commandSeconds'] = 10
        manager.workers_stop()


def test_explicit_timeout_interrupts_only_old_supervisor_and_starts_target(laboratory, make_release):
    config, manager, _ = laboratory
    first, second = make_release(config, 'e'), make_release(config, 'f')
    old_backend, new_backend = install_services(config, first), install_services(config, second)
    (old_backend / 'synthetic-hold').touch()
    old = manager.workers_start(first)
    until((old_backend / 'synthetic-busy').exists)
    config.timeouts['commandSeconds'] = .5
    transaction = WorkerUpdate(manager)
    try:
        assert transaction.rotate(second, interrupt=True)['phase'] == 'complete'
        current = read_json(config.directory / 'background.json')
        assert current['sha'] == second and current['instanceId'] != old['instanceId']
        assert not (old_backend / 'synthetic-completed').exists()
        assert read_json(config.directory / 'worker-update.json')['interruptAuthorizedAt']
    finally:
        config.timeouts['commandSeconds'] = 10
        (old_backend / 'synthetic-finish').touch()
        manager.workers_stop()


def test_failed_candidate_and_interrupted_publication_recover_without_duplicate_launch(laboratory, make_release, monkeypatch):
    config, manager, _ = laboratory
    first, second = make_release(config, 'c'), make_release(config, 'd')
    old_backend, new_backend = install_services(config, first), install_services(config, second)
    (old_backend / 'synthetic-hold').touch()
    old = manager.workers_start(first)
    until((old_backend / 'synthetic-busy').exists)
    (old_backend / 'synthetic-finish').touch()
    apps = new_backend / 'samplejobs/apps.py'
    apps.write_text(apps.read_text() + '''
            if not Path('allow-start').exists():
                raise RuntimeError('injected local startup failure')
''')
    transaction = WorkerUpdate(manager)
    config.timeouts['commandSeconds'] = 10
    try:
        with pytest.raises(RuntimeError, match='supervisor exited'):
            transaction.rotate(second)
        assert read_json(config.directory / 'worker-update.json')['fromInstanceId'] == old['instanceId']
        assert read_json(config.directory / 'worker-control/state.json')['phase'] != 'open'
        assert not (new_backend / 'synthetic-ticks').exists()
        (new_backend / 'allow-start').touch()
        original = transaction.save
        interrupted = False
        def save(value, step=None):
            nonlocal interrupted
            original(value, step)
            if step == 'resuming' and not interrupted:
                interrupted = True
                raise OSError('injected interruption before publication')
        monkeypatch.setattr(transaction, 'save', save)
        with pytest.raises(RuntimeError, match='injected interruption'):
            transaction.rotate(second)
        staged = read_json(config.directory / 'background.json')
        config.timeouts['commandSeconds'] = 10
        assert transaction.rotate(second)['phase'] == 'complete'
        assert read_json(config.directory / 'background.json')['instanceId'] == staged['instanceId']
        assert (new_backend / 'synthetic-starts').read_text().splitlines() == ['start', 'start']
    finally:
        (old_backend / 'synthetic-finish').touch()
        manager.workers_stop()
