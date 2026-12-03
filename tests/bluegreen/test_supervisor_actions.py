from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.bluegreen import supervisor_actions as actions
from deploy.bluegreen.worker_protocol import Controller
from deploy.bluegreen.store import atomic_json, read_json


@pytest.fixture
def maintenance(tmp_path, monkeypatch):
    directory = tmp_path / 'bluegreen'
    instance = directory / 'background/old'
    instance.mkdir(parents=True)
    config = SimpleNamespace(environment='DEV', directory=directory, root=tmp_path,
                             release=lambda sha: tmp_path / 'releases' / sha)
    control = Controller(directory / 'worker-control')
    control.initialize('old')
    control.open('old')
    record = {'instanceId': 'old', 'environment': 'DEV', 'sha': 'aaaaaaaa', 'phase': 'running',
              'protocol': 'worker-drain-v1', 'release': str(config.release('aaaaaaaa')),
              'workerControlDir': str(control.root), 'stopFile': str(instance / 'stop'),
              'process': {'pid': 123, 'created': 1}}
    atomic_json(directory / 'background.json', record)
    calls = []
    class Manager:
        def __init__(self): self.config = config
        def reconcile_background_process(self, record): pass
        def wait_background(self, record): calls.append('ready')
        def workers_stop(self, record, wait=False):
            assert wait is False
            control.request('old')
            if control.status()['units']:
                return {**record, 'phase': 'draining'}
            control.confirm_stopped('old')
            return {**record, 'phase': 'stopped'}
        def workers_start(self, sha, update_id):
            assert sha == 'aaaaaaaa' and update_id.startswith('manual-')
            calls.append('start')
            control.initialize('new')
            control.open('new')
            return {**record, 'instanceId': 'new'}
    monkeypatch.setattr(actions, 'controller', lambda *args: control)
    monkeypatch.setattr(actions.processes, 'owned', lambda record: False)
    return Manager(), control, record, calls


def test_restart_waits_for_long_job_and_duplicate_id_does_not_restart_again(maintenance):
    manager, control, record, calls = maintenance
    lease = control.reserve('long-job')
    first = actions.advance(manager, 'restart', 'a' * 32, expected_instance='old')
    assert first['phase'] == 'draining' and 'start' not in calls
    assert control.status()['units']
    lease.close()
    assert actions.advance(manager, 'restart', 'a' * 32)['phase'] == 'complete'
    assert actions.advance(manager, 'restart', 'a' * 32)['phase'] == 'complete'
    assert calls.count('start') == 1


def test_start_of_ready_supervisor_is_noop(maintenance, monkeypatch):
    manager, control, record, calls = maintenance
    monkeypatch.setattr(actions.processes, 'owned', lambda record: True)
    assert actions.advance(manager, 'start', 'b' * 32, expected_instance='old')['phase'] == 'complete'
    assert calls == ['ready']
    assert control.read()['phase'] == 'open'


def test_start_does_not_ignore_existing_stop_request(maintenance, monkeypatch):
    manager, control, record, calls = maintenance
    monkeypatch.setattr(actions.processes, 'owned', lambda record: True)
    lease = control.reserve('long-job')
    Path(record['stopFile']).touch()
    assert actions.advance(manager, 'start', '0' * 32, expected_instance='old')['phase'] == 'draining'
    assert calls == []
    lease.close()


def test_cancel_all_preserves_reused_pid_and_stops_automatic_resume(maintenance):
    import os
    import psutil
    manager, control, record, calls = maintenance
    lease = control.reserve('robot:production')
    lease.bind_child(os.getpid())
    unit = read_json(lease.path)
    unit['child']['created'] -= 100
    atomic_json(lease.path, unit)
    update = manager.config.directory / 'worker-update.json'
    atomic_json(update, {'phase': 'blocked', 'toSha': 'bbbbbbbb'})
    queue_calls = []
    def queue(*args):
        queue_calls.append(1)
        return {'biCancelled': 2, 'biInterrupted': 0, 'biBlocked': 0}
    result = actions.advance(manager, 'cancel-all', 'c' * 32, expected_instance='old', queue_cancel=queue)
    assert result['phase'] == 'partial'
    assert result['counts']['robotsBlocked'] == 1
    assert result['counts']['biCancelled'] == 2
    assert lease.path.exists() and psutil.Process(os.getpid()).is_running()
    assert read_json(update)['operatorCancelled'] is True
    assert Path(record['stopFile']).exists()
    assert actions.advance(manager, 'cancel-all', 'c' * 32, queue_cancel=queue)['phase'] == 'partial'
    assert len(queue_calls) == 1 and not calls


def test_action_refuses_changed_instance_and_foreign_journal_paths(maintenance):
    manager, control, record, calls = maintenance
    with pytest.raises(RuntimeError, match='mudou'):
        actions.advance(manager, 'restart', 'd' * 32, expected_instance='other')
    record['stopFile'] = str(manager.config.root.parent / 'foreign-stop')
    atomic_json(manager.config.directory / 'background.json', record)
    result = actions.advance(manager, 'restart', 'e' * 32, expected_instance='old')
    assert result['phase'] == 'blocked' and not calls


def test_explicit_cancellation_blocks_recovery_before_inspecting_web():
    from deploy.bluegreen.worker_recovery import validate_intent
    manager = SimpleNamespace(config=SimpleNamespace())
    with pytest.raises(ValueError, match='operator_cancelled'):
        validate_intent(manager, {'operatorCancelled': True})


def test_native_cancel_is_scoped_and_does_not_cancel_a_later_run(tmp_path, monkeypatch):
    import server_automations as native
    config = {'logDir': str(tmp_path / 'logs')}
    for env in ('DEV', 'MAIN'):
        atomic_json(native._state_path(config, 'production', env), {
            'targetEnvironment': env, 'running': True, 'supervisorPid': 123, 'startedAt': 'one'})
    manifest = tmp_path / 'cancel-native.json'
    result = actions.cancel_native(config, 'DEV', manifest)
    assert result['nativeStopsRequested'] == 1 and result['nativePending'] == 1
    assert native._stop_path(config, 'production', 'DEV').exists()
    assert not native._stop_path(config, 'production', 'MAIN').exists()
    native._stop_path(config, 'production', 'DEV').unlink()
    atomic_json(native._state_path(config, 'production', 'DEV'), {
        'targetEnvironment': 'DEV', 'running': True, 'supervisorPid': 124, 'startedAt': 'later'})
    assert actions.cancel_native(config, 'DEV', manifest)['nativeBlocked'] == 1
    assert not native._stop_path(config, 'production', 'DEV').exists()


def test_later_cancellation_invalidates_an_earlier_restart(maintenance):
    manager, control, record, calls = maintenance
    lease = control.reserve('long-job')
    assert actions.advance(manager, 'restart', '4' * 32, expected_instance='old',
                           requested_at='2026-12-03T10:00:00+00:00')['phase'] == 'draining'
    actions.advance(manager, 'cancel-all', '5' * 32, expected_instance='old',
                    requested_at='2026-12-03T10:01:00+00:00',
                    queue_cancel=lambda *args: {'biBlocked': 0})
    lease.close()
    assert actions.advance(manager, 'restart', '4' * 32)['phase'] == 'blocked'
    assert 'start' not in calls


def test_fresh_start_settles_only_proven_cancelled_update_without_robot_resume(maintenance):
    manager, control, record, calls = maintenance
    directory = manager.config.directory / 'supervisor-actions'
    atomic_json(directory / 'operator-cancel.json', {'id': '8' * 32, 'createdAt': '2000-01-01T00:00:00+00:00'})
    atomic_json(directory / ('8' * 32 + '.json'), {'id': '8' * 32, 'environment': 'DEV',
                'operation': 'cancel-all', 'phase': 'complete', 'counts': {}})
    update = manager.config.directory / 'worker-update.json'
    atomic_json(update, {'phase': 'blocked', 'operatorCancelled': True, 'operatorCancelId': '8' * 32,
                        'fromRecord': record, 'robots': ['production'], 'resumed': []})
    result = actions.advance(manager, 'start', '9' * 32, expected_instance='old')
    assert result['phase'] == 'complete'
    assert read_json(update)['step'] == 'operator-cancelled'
    assert read_json(directory / ('9' * 32 + '-cancelled-update.json'))['resumed'] == []
    assert calls == ['start']


def test_intentional_operator_pause_is_not_a_critical_drain_alert(tmp_path):
    from deploy.bluegreen.worker_diagnostics import public_snapshot
    from deploy.bluegreen.worker_alerts import alerts_for
    atomic_json(tmp_path / 'worker-update.json', {'id': 'cancelled', 'phase': 'blocked',
                'operatorCancelled': True, 'drainStartedAt': 1, 'robots': ['production'], 'resumed': []})
    snapshot = public_snapshot(tmp_path, now=20000)
    assert snapshot['servicesPending'] == []
    assert snapshot['recovery']['outcome'] == 'paused'
    assert alerts_for(snapshot, {}, now=20000)[0] == []
