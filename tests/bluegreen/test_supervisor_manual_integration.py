import subprocess
import sys
import time
from pathlib import Path

from deploy.bluegreen import supervisor_actions as actions, worker_protocol as drain, processes
from deploy.bluegreen.store import read_json, atomic_json
from test_worker_auto_integration import dev_lab
from test_worker_update_integration import install_services
from test_worker_drain import until


def test_start_existing_stopped_release_without_build_or_robot_autostart(dev_lab, make_release):
    config, manager, _, _ = dev_lab
    sha = make_release(config, 'a')
    backend = install_services(config, sha)
    old = manager.workers_start(sha)
    # Reproduce a previously promoted generation whose private journal remains
    # the candidate journal while background.json is the published alias.
    old['journalPath'] = str(config.directory / 'background-candidate.json')
    atomic_json(config.directory / 'background.json', old)
    atomic_json(Path(old['journalPath']), old)
    manager.workers_stop(record=old)
    assert read_json(config.directory / 'background.json')['phase'] == 'running'
    metadata = (config.release(sha) / 'meta.json').read_bytes()
    autostart = (backend / 'broad-autostart-called').stat().st_mtime_ns
    try:
        result = actions.advance(manager, 'start', '1' * 32, expected_instance=old['instanceId'])
        assert result['phase'] == 'complete'
        target = read_json(config.directory / 'background.json')
        assert target['sha'] == sha and target['instanceId'] != old['instanceId']
        assert actions.advance(manager, 'start', '1' * 32)['phase'] == 'complete'
        assert read_json(config.directory / 'background.json')['instanceId'] == target['instanceId']
        assert (config.release(sha) / 'meta.json').read_bytes() == metadata
        assert (backend / 'broad-autostart-called').stat().st_mtime_ns == autostart
    finally:
        manager.workers_stop()


def test_restart_preserves_long_work_until_completion(dev_lab, make_release):
    config, manager, _, _ = dev_lab
    sha = make_release(config, 'b')
    backend = install_services(config, sha)
    (backend / 'synthetic-hold').touch()
    old = manager.workers_start(sha)
    until((backend / 'synthetic-busy').exists)
    try:
        assert actions.advance(manager, 'restart', '2' * 32, expected_instance=old['instanceId'])['phase'] == 'draining'
        assert processes.owned(old['process'])
        assert not (backend / 'synthetic-completed').exists()
        (backend / 'synthetic-finish').touch()
        until(lambda: Path(old['stoppedFile']).exists())
        result = actions.advance(manager, 'restart', '2' * 32)
        for attempt in range(100):
            if result['phase'] != 'draining':
                break
            time.sleep(.1)
            result = actions.advance(manager, 'restart', '2' * 32)
        assert result['phase'] == 'complete', result
        assert read_json(config.directory / 'background.json')['sha'] == sha
        assert (backend / 'synthetic-completed').exists()
    finally:
        (backend / 'synthetic-finish').touch()
        manager.workers_stop()


def test_explicit_cancel_signals_only_registered_robot_and_never_restarts(dev_lab, make_release, monkeypatch):
    config, manager, _, _ = dev_lab
    sha = make_release(config, 'c')
    install_services(config, sha)
    old = manager.workers_start(sha)
    monkeypatch.setenv('PPLID_WORKER_CONTROL_DIR', old['workerControlDir'])
    monkeypatch.setenv('PPLID_WORKER_OWNER', old['instanceId'])
    child = drain.popen([sys.executable, '-c', 'import time;time.sleep(60)'],
                        _kind='robot:local-test', creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        result = actions.advance(manager, 'cancel-all', '3' * 32, expected_instance=old['instanceId'],
                                 queue_cancel=lambda *args: {'biCancelled': 0, 'biInterrupted': 0, 'biBlocked': 0})
        for attempt in range(100):
            if result['phase'] in ('complete', 'partial', 'blocked'):
                break
            time.sleep(.1)
            result = actions.advance(manager, 'cancel-all', '3' * 32,
                                     queue_cancel=lambda *args: {'biCancelled': 0, 'biInterrupted': 0, 'biBlocked': 0})
        child.wait(timeout=5)
        assert result['phase'] == 'complete', result
        assert result['counts']['robotsSignalled'] == 1
        assert read_json(config.directory / 'background.json')['instanceId'] == old['instanceId']
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        manager.workers_stop()


def test_queue_adapter_uses_installed_python_without_app_autostart(dev_lab, make_release):
    config, manager, _, _ = dev_lab
    sha = make_release(config, 'd')
    backend = install_services(config, sha)
    record = manager.workers_start(sha)
    source_env = (backend / '.env').read_bytes()
    try:
        result = actions.advance(manager, 'cancel-all', '6' * 32, expected_instance=record['instanceId'],
                                 queue_cancel=actions.queue_adapter(config))
        # Synthetic release deliberately lacks the queue API. This is a refusal,
        # never silent success or an application update.
        assert result['phase'] == 'partial' and result['counts']['biBlocked'] == 1
        assert (backend / '.env').read_bytes() == source_env
        assert (backend / 'synthetic-starts').read_text().splitlines() == ['start']
        assert (config.directory / 'supervisor-actions' / ('6' * 32 + '-bi-runtime/action.log')).exists()
    finally:
        manager.workers_stop()
