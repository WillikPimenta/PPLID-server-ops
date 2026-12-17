"""Fault boundaries for durable rotation; no corporate jobs or databases."""
import copy
from types import SimpleNamespace

import pytest

from deploy.bluegreen import worker_protocol as protocol
from deploy.bluegreen import worker_update as update
from deploy.bluegreen.store import atomic_json, read_json
from deploy.bluegreen.supervisor_control import ControlError


@pytest.fixture
def rotation(tmp_path, monkeypatch):
    control = protocol.Controller(tmp_path / 'control')
    control.initialize('old')
    control.open('old')
    leases = [control.reserve('robot:production', unique=True), control.reserve('robot:prioridades_nh', unique=True),
              control.reserve('database-job')]
    configs = {'production': {'interval': 60, 'auto_start': False},
               'prioridades_nh': {'interval': 90, 'auto_start': True},
               'brflow_presence': {'auto_start': True}}
    log = []
    path = tmp_path / 'background.json'
    atomic_json(path, {'sha': 'aaaaaaaa', 'instanceId': 'old', 'release': 'old-release',
                       'workerControlDir': str(control.root), 'phase': 'running'})

    class Manager:
        config = SimpleNamespace(directory=tmp_path, environment='MAIN', release=lambda sha: tmp_path / sha)
        fail_stop = False
        fail_start = False
        running = {'production', 'prioridades_nh'}

        def contract(self, *args):
            log.append('contract')

        def resources(self):
            log.append('resources')

        def workers_stop(self):
            log.append('stop')
            assert control.status()['phase'] == 'quiescing'
            if self.fail_stop:
                raise RuntimeError('Job still draining')
            for lease in leases:
                lease.close()
            control.confirm_stopped('old')
            record = read_json(path)
            record['phase'] = 'stopped'
            atomic_json(path, record)

        def workers_start(self, sha, *, update_id=None):
            record = read_json(path)
            if record['sha'] == sha and record['phase'] == 'running':
                return record
            assert control.status()['phase'] == 'stopped'
            if self.fail_start:
                raise RuntimeError('Launch interrupted')
            log.append('start:' + sha)
            control.initialize('new')
            control.open('new')
            self.running = set()
            record.update(sha=sha, instanceId='new', phase='running', workerUpdateId=update_id)
            atomic_json(path, record)
            return record

        def wait_background(self, record):
            assert record['instanceId'] == 'new'
            log.append('ready')

    manager = Manager()
    transaction = update.WorkerUpdate(manager)
    ledger = {}

    def call(generation, service, method, *args, command_id=None, **kwargs):
        assert read_json(path)['instanceId'] == generation
        if method == 'robot_configs':
            return copy.deepcopy(configs)
        if method == 'status':
            return {mode: {'running': mode in manager.running, 'runtime': {}} for mode in configs}
        assert method == 'start'
        if command_id not in ledger:
            assert generation == 'new'
            log.append('resume:' + args[0])
            manager.running.add(args[0])
            ledger[command_id] = [True, 'started']
        return ledger[command_id]

    monkeypatch.setattr(transaction, 'call', call)
    monkeypatch.setattr(update, 'controller', lambda *args: control)
    monkeypatch.setattr(update, 'verify_stopped', lambda record: None)
    monkeypatch.setattr(update, '_protect', lambda blob, decrypt=False: blob[7:][::-1] if decrypt else b'sealed:' + blob[::-1])
    return transaction, manager, control, configs, log, leases


def test_restore_drained_worker_reuses_checkpoint_and_resumes_previous_version(rotation):
    transaction, manager, _, _, log, _ = rotation
    transaction.rotate('bbbbbbbb', 'same-run', drain_only=True)
    saved = read_json(transaction.path)
    assert transaction.drained_source('bbbbbbbb', 'same-run') == 'aaaaaaaa'
    transaction.retarget_drained('bbbbbbbb', 'aaaaaaaa', 'same-run')
    transaction.retarget_drained('bbbbbbbb', 'aaaaaaaa', 'same-run')
    restored = read_json(transaction.path)
    assert restored['id'] == saved['id'] and restored['snapshotBlob'] == saved['snapshotBlob']
    result = transaction.rotate('aaaaaaaa', 'same-run')
    assert result['phase'] == 'complete'
    assert manager.running == {'production', 'prioridades_nh'}
    assert log.count('start:aaaaaaaa') == 1 and 'start:bbbbbbbb' not in log


def test_rotation_preserves_only_active_intent_and_orders_drain_before_launch(rotation):
    transaction, manager, control, configs, log, _ = rotation
    result = transaction.rotate('bbbbbbbb', 'test')
    assert result['phase'] == 'complete'
    assert result['robots'] == ['prioridades_nh', 'production']
    assert manager.running == {'production', 'prioridades_nh'}
    assert log.index('stop') < log.index('start:bbbbbbbb') < log.index('resume:production')
    assert 'brflow_presence' not in result['robots']  # Saved auto_start alone is not active intent.
    assert control.status()['instanceId'] == 'new'
    persisted = transaction.path.read_text()
    assert '"interval"' not in persisted and 'snapshotBlob' in persisted
    assert 'snapshotBlob' not in result
    transaction.rotate('bbbbbbbb')
    assert log.count('start:bbbbbbbb') == 1
    assert log.count('resume:production') == 1


@pytest.mark.parametrize('boundary', ['quiescing', 'stopped', 'starting', 'resuming', 'complete'])
def test_restart_after_each_durable_transition_is_idempotent(rotation, monkeypatch, boundary):
    transaction, manager, control, configs, log, _ = rotation
    original = transaction.save
    failed = False

    def interrupted(value, step=None):
        nonlocal failed
        original(value, step)
        if step == boundary and not failed:
            failed = True
            raise RuntimeError('Orchestrator interrupted')

    monkeypatch.setattr(transaction, 'save', interrupted)
    with pytest.raises(RuntimeError, match='background update blocked'):
        transaction.rotate('bbbbbbbb')
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'
    assert log.count('start:bbbbbbbb') == 1
    assert log.count('resume:production') == 1


def test_drain_timeout_keeps_old_jobs_and_resumes_when_completed(rotation):
    transaction, manager, control, _, log, _ = rotation
    manager.fail_stop = True
    with pytest.raises(RuntimeError, match='still draining'):
        transaction.rotate('bbbbbbbb')
    assert control.status()['units']
    assert not any(event.startswith('start:') for event in log)
    saved = read_json(transaction.path)
    assert saved['phase'] == 'blocked' and saved['step'] == 'quiescing'
    manager.fail_stop = False
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'


def test_config_change_blocks_without_overwriting_settings_or_starting_robots(rotation):
    transaction, manager, _, configs, log, _ = rotation
    manager.fail_start = True
    with pytest.raises(RuntimeError, match='Launch interrupted'):
        transaction.rotate('bbbbbbbb')
    configs['production']['interval'] = 360
    manager.fail_start = False
    with pytest.raises(RuntimeError, match='configuration changed'):
        transaction.rotate('bbbbbbbb')
    assert configs['production']['interval'] == 360
    assert not any(event.startswith('resume:') for event in log)


def test_unknown_active_robot_blocks_before_closing_admission(rotation):
    transaction, manager, control, _, log, leases = rotation
    leases.append(control.reserve('robot:one-shot-export'))
    with pytest.raises(RuntimeError, match='safe automatic resume policy'):
        transaction.rotate('bbbbbbbb')
    assert control.status()['phase'] == 'open'
    assert 'stop' not in log


def test_unfinished_update_rejects_different_target(rotation):
    transaction, manager, _, _, _, _ = rotation
    manager.fail_stop = True
    with pytest.raises(RuntimeError):
        transaction.rotate('bbbbbbbb')
    with pytest.raises(RuntimeError, match='Another worker update'):
        transaction.rotate('cccccccc')


def test_new_generation_change_never_replays_old_start_commands(rotation):
    transaction, manager, _, _, log, _ = rotation
    original = transaction.call

    def interrupted(generation, service, method, *args, **kwargs):
        if generation == 'new' and method == 'start':
            result = original(generation, service, method, *args, **kwargs)
            raise RuntimeError('Lost RPC response')
        return original(generation, service, method, *args, **kwargs)

    transaction.call = interrupted
    with pytest.raises(RuntimeError, match='Lost RPC response'):
        transaction.rotate('bbbbbbbb')
    record = read_json(transaction.background)
    record['instanceId'] = 'third'
    atomic_json(transaction.background, record)
    transaction.call = original
    with pytest.raises(RuntimeError, match='generation changed'):
        transaction.rotate('bbbbbbbb')
    assert log.count('start:bbbbbbbb') == 1
    assert not any('aaaaaaaa' in event for event in log)


def test_no_supervisor_is_not_implicitly_enabled(rotation):
    transaction, _, _, _, log, _ = rotation
    transaction.background.unlink()
    assert transaction.rotate('bbbbbbbb')['phase'] == 'not-configured'
    assert not log


def test_overlap_checkpoints_continuous_services_without_replaying_one_shot_robot(rotation):
    transaction, manager, control, _, _, leases = rotation
    one_shot = control.reserve('robot:one-shot', unique=True)
    leases.append(one_shot)
    value = {'overlap': True}
    record = read_json(transaction.background)
    transaction.checkpoint(value, record)
    assert value['nonResumable'] == ['one-shot']
    assert value['robots'] == ['prioridades_nh', 'production']
    assert 'one-shot' not in update._unseal(value['snapshotBlob'])
    assert any(u['kind'] == 'robot:one-shot' for u in control.status()['units'])


def test_launch_succeeded_but_result_was_lost_reuses_target_generation(rotation):
    transaction, manager, _, _, log, _ = rotation
    original = manager.workers_start
    failed = False

    def interrupted(sha, **kwargs):
        nonlocal failed
        result = original(sha, **kwargs)
        if not failed:
            failed = True
            raise RuntimeError('Launch response lost')
        return result

    manager.workers_start = interrupted
    with pytest.raises(RuntimeError, match='Launch response lost'):
        transaction.rotate('bbbbbbbb')
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'
    assert log.count('start:bbbbbbbb') == 1


def test_resume_rpc_response_lost_reuses_command_id_without_duplicate(rotation):
    transaction, manager, _, _, log, _ = rotation
    original = transaction.call
    commands = []
    failed = False

    def interrupted(generation, service, method, *args, **kwargs):
        nonlocal failed
        result = original(generation, service, method, *args, **kwargs)
        if method == 'start':
            commands.append(kwargs['command_id'])
            if not failed:
                failed = True
                raise RuntimeError('Resume acknowledgement lost')
        return result

    transaction.call = interrupted
    with pytest.raises(RuntimeError, match='Resume acknowledgement lost'):
        transaction.rotate('bbbbbbbb')
    assert read_json(transaction.path)['pendingCommand'] == commands[0]
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'
    assert commands[0] == commands[1]
    assert log.count('resume:prioridades_nh') == 1


def test_transient_resume_errors_are_confirmed_during_the_same_rotation(rotation, monkeypatch):
    transaction, _, _, _, log, _ = rotation
    original = transaction.call
    commands = []
    errors = iter(('timeout_outcome_unknown', 'busy', 'unavailable_outcome_unknown'))
    monkeypatch.setattr(update, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))

    def delayed(generation, service, method, *args, **kwargs):
        if method == 'start' and args[0] == 'production':
            commands.append((generation, kwargs['command_id'], kwargs['robot_config']))
            result = original(generation, service, method, *args, **kwargs)
            if len(commands) > 1:
                assert read_json(transaction.path)['awaitingResumeConfirmation'] is True
            code = next(errors, None)
            if code:
                raise ControlError(code)
            return result
        return original(generation, service, method, *args, **kwargs)

    monkeypatch.setattr(transaction, 'call', delayed)
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'
    assert commands == [commands[0]] * 4
    assert log.count('resume:production') == 1
    saved = read_json(transaction.path)
    assert 'pendingCommand' not in saved
    assert 'awaitingResumeConfirmation' not in saved


@pytest.mark.parametrize('code, attempts', [('timeout_outcome_unknown', 2), ('wrong_generation', 1)])
def test_resume_confirmation_stays_bounded_and_preserves_pending_command(rotation, monkeypatch, code, attempts):
    transaction, _, _, _, _, _ = rotation
    original = transaction.call
    clock = iter((0, 0, update.RESUME_CONFIRMATION_SECONDS))
    monkeypatch.setattr(update, 'time', SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None))
    commands = []

    def failed(generation, service, method, *args, **kwargs):
        if method == 'start':
            commands.append(kwargs['command_id'])
            raise ControlError(code)
        return original(generation, service, method, *args, **kwargs)

    monkeypatch.setattr(transaction, 'call', failed)
    with pytest.raises(RuntimeError, match=code):
        transaction.rotate('bbbbbbbb')
    saved = read_json(transaction.path)
    assert saved['phase'] == 'blocked'
    assert commands == [saved['pendingCommand']] * attempts
    assert 'resumeAttempts' not in saved
    assert 'awaitingResumeConfirmation' not in saved


def test_resume_acknowledged_but_progress_write_lost_does_not_relaunch(rotation, monkeypatch):
    transaction, manager, _, _, log, _ = rotation
    original = transaction.save
    failed = False

    def interrupted(value, step=None):
        nonlocal failed
        if value.get('resumed') and not step and not failed:
            failed = True
            raise RuntimeError('Resume checkpoint unavailable')
        return original(value, step)

    monkeypatch.setattr(transaction, 'save', interrupted)
    with pytest.raises(RuntimeError, match='checkpoint unavailable'):
        transaction.rotate('bbbbbbbb')
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'
    assert log.count('resume:prioridades_nh') == 1


def test_resume_ack_is_not_enough_when_service_did_not_stay_running(rotation):
    transaction, manager, _, _, log, _ = rotation
    original = transaction.call

    def start_then_exit(generation, service, method, *args, **kwargs):
        result = original(generation, service, method, *args, **kwargs)
        if generation == 'new' and method == 'start':
            manager.running.discard(args[0])
        return result

    transaction.call = start_then_exit
    with pytest.raises(RuntimeError, match='not running'):
        transaction.rotate('bbbbbbbb')
    assert read_json(transaction.path)['phase'] == 'blocked'


def test_stopped_supervisor_is_not_implicitly_enabled(rotation):
    transaction, _, _, _, log, _ = rotation
    record = read_json(transaction.background)
    record['phase'] = 'stopped'
    atomic_json(transaction.background, record)
    assert transaction.rotate('bbbbbbbb')['phase'] == 'disabled'
    assert not log


def test_concurrent_ui_stop_before_admission_closure_is_not_resumed(rotation):
    transaction, manager, control, _, log, _ = rotation
    original = transaction.call

    def concurrent_stop(generation, service, method, *args, **kwargs):
        result = original(generation, service, method, *args, **kwargs)
        if generation == 'old' and method == 'status' and control.read()['phase'] == 'quiescing':
            result['prioridades_nh'] = {'running': False, 'runtime': {'status': 'Parada solicitada'},
                                       'execution': {'result': 'interrompido'}}
        return result

    transaction.call = concurrent_stop
    result = transaction.rotate('bbbbbbbb')
    assert result['phase'] == 'complete' and result['checkpointVerified'] is True
    assert result['robots'] == ['production']
    assert 'resume:prioridades_nh' not in log


def test_unavailable_post_closure_verification_blocks_rotation_safely(rotation):
    transaction, _, control, _, log, _ = rotation
    original = transaction.call

    def unavailable(generation, service, method, *args, **kwargs):
        if generation == 'old' and control.read()['phase'] == 'quiescing':
            raise RuntimeError('Legacy bridge unavailable; robot intent unverified')
        return original(generation, service, method, *args, **kwargs)

    transaction.call = unavailable
    with pytest.raises(RuntimeError, match='intent unverified'):
        transaction.rotate('bbbbbbbb')
    saved = read_json(transaction.path)
    assert saved['checkpointVerified'] is False and saved['step'] == 'quiescing'
    assert control.status()['units']
    assert 'stop' not in log and not any(event.startswith('start:') for event in log)
    transaction.call = original
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'


def test_natural_cycle_exit_after_closure_keeps_continuous_service_intent(rotation):
    transaction, _, control, _, log, _ = rotation
    original = transaction.call

    def natural_exit(generation, service, method, *args, **kwargs):
        result = original(generation, service, method, *args, **kwargs)
        if generation == 'old' and method == 'status' and control.read()['phase'] == 'quiescing':
            result['production'] = {'running': False, 'runtime': {'status': 'Concluído com sucesso'},
                                    'execution': {'result': 'sucesso'}}
        return result

    transaction.call = natural_exit
    assert transaction.rotate('bbbbbbbb')['phase'] == 'complete'
    assert 'resume:production' in log
