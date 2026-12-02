from datetime import datetime, timezone
from pathlib import Path

import pytest

from deploy.bluegreen import orphan_recovery as recovery
from deploy.bluegreen.store import atomic_json, read_json
from deploy.bluegreen.worker_protocol import Controller


@pytest.fixture
def generation(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery.psutil, 'boot_time', lambda: 1000)
    def absent(pid):
        raise recovery.psutil.NoSuchProcess(pid)
    monkeypatch.setattr(recovery.psutil, 'Process', absent)
    control = Controller(tmp_path / 'control')
    control.initialize('abc123')
    identity = {'pid': 9911, 'created': 500, 'exe': 'old-python', 'cmdline': ['worker']}
    state = control.read()
    state.update(phase='open', owner=identity, retiredGroups=['old-web'])
    atomic_json(control.state, state)
    unit = {'token': 'abc', 'kind': 'robot:production', 'instanceId': 'abc123',
            'owner': identity, 'child': {'pid': 9912, 'created': 501},
            'claimed': {**identity, 'pid': 9913, 'created': 502}}
    atomic_json(control.units / 'abc.json', unit)
    record = {'protocol': 'worker-drain-v1', 'instanceId': 'abc123', 'sha': 'abcdef1',
              'process': identity, 'phase': 'running',
              'startedAt': datetime.fromtimestamp(500, timezone.utc).isoformat(),
              'stoppedFile': str(tmp_path / 'background/stopped.json')}
    return control, record, unit


def test_reboot_archives_evidence_and_allows_next_generation(generation):
    control, record, unit = generation
    result = recovery.recover_after_reboot(record, control)
    assert result['phase'] == 'stopped'
    assert not list(control.units.glob('*.json'))
    evidence = read_json(Path(result['recoveryEvidence']))
    assert evidence['units']['abc.json'] == unit
    assert evidence['admission']['phase'] == 'open'
    receipt = read_json(Path(record['stoppedFile']))
    assert receipt['drained'] and receipt['recovered']
    assert receipt['reason'] == 'verified-os-reboot'
    recovery.recover_after_reboot(record, control)
    control.initialize('new')
    assert control.read()['retiredGroups'] == ['old-web']


@pytest.mark.parametrize('stage', [1, 2, 3, 4])
def test_resume_after_interruption_at_each_persistent_transition(generation, monkeypatch, stage):
    control, record, unit = generation
    original = recovery.atomic_json
    calls = 0
    def interrupt(path, value):
        nonlocal calls
        calls += 1
        if calls == stage:
            raise OSError('injected disk write failure')
        original(path, value)
    monkeypatch.setattr(recovery, 'atomic_json', interrupt)
    with pytest.raises(OSError, match='injected'):
        recovery.recover_after_reboot(record, control)
    monkeypatch.setattr(recovery, 'atomic_json', original)
    result = recovery.recover_after_reboot(record, control)
    assert control.read()['phase'] == 'stopped'
    assert read_json(Path(result['recoveryEvidence']))['units']['abc.json'] == unit


def test_same_boot_dead_pid_is_not_proof_children_exited(generation):
    control, record, _ = generation
    record['startedAt'] = datetime.fromtimestamp(1100, timezone.utc).isoformat()
    with pytest.raises(RuntimeError, match='Same-boot'):
        recovery.recover_after_reboot(record, control)
    assert (control.units / 'abc.json').exists()
    assert control.read()['phase'] == 'open'


def test_matching_live_process_blocks_even_if_boot_timestamp_disagrees(generation, monkeypatch):
    control, record, _ = generation
    class Existing:
        def create_time(self):
            return 500
    monkeypatch.setattr(recovery.psutil, 'Process', lambda pid: Existing())
    with pytest.raises(RuntimeError, match='still exists'):
        recovery.recover_after_reboot(record, control)
    assert (control.units / 'abc.json').exists()


def test_reused_pids_are_not_mistaken_for_old_owners(generation, monkeypatch):
    control, record, _ = generation
    class Reused:
        def create_time(self):
            return 1100
    monkeypatch.setattr(recovery.psutil, 'Process', lambda pid: Reused())
    assert recovery.recover_after_reboot(record, control)['phase'] == 'stopped'


def test_inaccessible_identity_blocks_recovery(generation, monkeypatch):
    control, record, _ = generation
    def inaccessible(pid):
        raise recovery.psutil.AccessDenied(pid)
    monkeypatch.setattr(recovery.psutil, 'Process', inaccessible)
    with pytest.raises(RuntimeError, match='inaccessible'):
        recovery.recover_after_reboot(record, control)
    assert (control.units / 'abc.json').exists()


@pytest.mark.parametrize('role', ['owner', 'child', 'claimed'])
def test_live_or_reused_identity_in_lease_preserves_every_record(generation, role):
    control, record, unit = generation
    unit[role]['created'] = 1100
    atomic_json(control.units / 'abc.json', unit)
    with pytest.raises(RuntimeError, match='predate'):
        recovery.recover_after_reboot(record, control)
    assert (control.units / 'abc.json').exists()
    assert not Path(record['stoppedFile']).exists()


def test_foreign_generation_is_not_recovered(generation):
    control, record, unit = generation
    unit['instanceId'] = 'other'
    atomic_json(control.units / 'abc.json', unit)
    with pytest.raises(RuntimeError, match='Foreign'):
        recovery.recover_after_reboot(record, control)
    assert (control.units / 'abc.json').exists()


def test_ambiguous_launch_before_reboot_is_safe_but_unproven_launch_is_blocked(generation):
    control, record, unit = generation
    unit.pop('child')
    unit.pop('claimed')
    atomic_json(control.units / 'abc.json', unit)
    record['process'] = None
    recovery.recover_after_reboot(record, control)
    assert control.read()['phase'] == 'stopped'


def test_changed_record_cannot_be_erased_using_old_recovery_evidence(generation):
    control, record, unit = generation
    result = recovery.recover_after_reboot(record, control)
    unit['kind'] = 'unexpected'
    atomic_json(control.units / 'abc.json', unit)
    with pytest.raises(RuntimeError, match='changed'):
        recovery.recover_after_reboot(record, control)
    assert (control.units / 'abc.json').exists()
    assert read_json(Path(result['recoveryEvidence']))['units']['abc.json']['kind'] == 'robot:production'
