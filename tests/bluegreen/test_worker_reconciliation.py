import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.bluegreen.store import atomic_json, read_json
from deploy.bluegreen.worker_protocol import Controller
from deploy.bluegreen import worker_diagnostics as diag, worker_recovery as recovery
from deploy.bluegreen.worker_alerts import alerts_for
from deploy.bluegreen.job_guardian import account


def test_inspection_is_read_only_and_retains_legacy_observation_baseline(tmp_path):
    control = Controller(tmp_path / 'worker-control')
    control.initialize('old')
    control.open('old')
    lease = control.reserve('job')
    unit = read_json(lease.path)
    unit.pop('admittedAt')
    atomic_json(lease.path, unit)
    atomic_json(tmp_path / 'worker-update.json', {'id': 'update', 'phase': 'blocked', 'fromInstanceId': 'old',
                                               'robots': ['production'], 'resumed': []})
    before = {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    first = diag.diagnose(tmp_path, now=100)
    assert first['blockers'][0]['code'] == 'work_registered'
    assert {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before
    atomic_json(tmp_path / 'worker-recovery-monitor.json', {'observed': first['observed']})
    second = diag.diagnose(tmp_path, now=150)
    assert second['blockers'][0]['ageSeconds'] == 50
    assert second['blockers'][0]['ageBasis'] == 'observed'


def test_guardian_identity_heartbeat_and_completion_are_distinct(tmp_path, monkeypatch):
    identity = {'pid': 123, 'created': 10}
    record = {'guardian': identity, 'process': {'pid': 456, 'created': 20},
              'jobName': 'job', 'startedAt': 50, 'guardianStatusFile': str(tmp_path / 'status.json'),
              'accountingFile': str(tmp_path / 'receipt.json')}
    monkeypatch.setattr(diag, 'identity_state', lambda value: {**value, 'state': 'alive'})
    atomic_json(Path(record['guardianStatusFile']), {'guardian': identity, 'jobName': 'job',
                'root': record['process'], 'heartbeatAt': 100})
    assert diag.guardian_status(record, 110)['state'] == 'alive'
    assert diag.guardian_status(record, 116)['state'] == 'stale'
    monkeypatch.setattr(diag, 'identity_state', lambda value: {**value, 'state': 'reused'})
    assert diag.guardian_status(record, 116)['state'] == 'dead'
    atomic_json(Path(record['accountingFile']), {'complete': True, 'jobName': 'job', 'root': record['process']})
    assert diag.guardian_status(record, 120)['state'] == 'complete'


def test_witness_heartbeats_do_not_write_completion_before_tree_empty():
    times = iter([0, 4, 5, 6])
    counts = iter([2, 2, 1, 0])
    writes = []
    account(SimpleNamespace(active=lambda: next(counts)), 'receipt', 'status', 'job', {'pid': 1},
            write=lambda p, v: writes.append((p, v)), identity={'pid': 2},
            clock=lambda: next(times), sleep=lambda delay: None)
    assert [v['heartbeatAt'] for p, v in writes if p == 'status'] == [0, 5]
    assert writes[-1][0] == 'receipt' and writes[-1][1]['at'] == 6


def test_healthy_long_work_never_becomes_critical_and_ambiguity_escalates():
    settings = {'warnAfterSeconds': 600, 'criticalAfterSeconds': 1800}
    live = {'blockers': [{'code': 'work_running', 'instanceId': 'old'}], 'drainAgeSeconds': 2000}
    assert alerts_for(live, settings, {'work_running:old': 0}, now=2000)[0][0]['severity'] == 'warn'
    missing = {'blockers': [{'code': 'guardian_missing', 'instanceId': 'old'}]}
    alerts, baselines = alerts_for(missing, settings, now=10)
    assert alerts[0]['severity'] == 'warn'
    assert alerts_for(missing, settings, baselines, now=1810)[0][0]['severity'] == 'critical'
    assert alerts_for({'blockers': []}, settings, baselines, now=2000) == ([], {})


@pytest.fixture
def intent(tmp_path):
    config = SimpleNamespace(environment='DEV', directory=tmp_path, release=lambda sha: tmp_path / 'releases' / sha)
    manager = SimpleNamespace(config=config, read=lambda: {'active': 'A', 'slots': {'A': {'sha': 'bbbbbbbb'}}})
    old = {'instanceId': 'old', 'environment': 'DEV', 'sha': 'aaaaaaaa',
           'release': str(config.release('aaaaaaaa')), 'workerControlDir': str(tmp_path / 'worker-control'),
           'phase': 'running'}
    value = {'schemaVersion': 1, 'id': 'update', 'phase': 'blocked', 'step': 'overlap-transferring',
             'fromSha': 'aaaaaaaa', 'toSha': 'bbbbbbbb', 'fromInstanceId': 'old', 'fromRecord': old,
             'targetInstanceId': 'new', 'targetRecord': {**old, 'instanceId': 'new', 'sha': 'bbbbbbbb',
                                                        'release': str(config.release('bbbbbbbb'))},
             'overlap': True, 'updatedAt': 'one', 'resumed': []}
    atomic_json(tmp_path / 'worker-update.json', value)
    atomic_json(tmp_path / 'background.json', old)
    return manager, value


def test_reconcile_uses_recorded_target_and_preserves_progress_time(intent, monkeypatch):
    manager, value = intent
    calls = []
    def advance(self, sha, run_id): calls.append(sha)
    monkeypatch.setattr(recovery.WorkerUpdate, 'advance_once', advance)
    assert recovery.reconcile_once(manager, now=10)['outcome'] == 'pending'
    assert recovery.reconcile_once(manager, now=20)['lastProgressAt'] is None
    assert calls == ['bbbbbbbb', 'bbbbbbbb']


def test_permanent_failure_latches_until_manual_journal_change(intent, monkeypatch):
    manager, value = intent
    calls = []
    def advance(*args):
        calls.append(1)
        raise RuntimeError('configuration changed')
    monkeypatch.setattr(recovery.WorkerUpdate, 'advance_once', advance)
    assert recovery.reconcile_once(manager, now=10)['outcome'] == 'needs_operator'
    assert recovery.reconcile_once(manager, now=20)['outcome'] == 'needs_operator'
    assert len(calls) == 1
    value['updatedAt'] = 'manual-retry'
    atomic_json(manager.config.directory / 'worker-update.json', value)
    recovery.reconcile_once(manager, now=30)
    assert len(calls) == 2


def test_reconcile_rejects_main_before_any_io(tmp_path):
    manager = SimpleNamespace(config=SimpleNamespace(environment='MAIN', directory=tmp_path / 'missing'))
    with pytest.raises(ValueError, match='restricted'):
        recovery.reconcile_once(manager)
    assert list(tmp_path.iterdir()) == []


def test_cli_rejects_main_before_loading_machine_configuration(tmp_path, monkeypatch, capsys):
    import sys
    from deploy.bluegreen import cli
    monkeypatch.setattr(sys, 'argv', ['cli', 'workers-reconcile', '--environment', 'MAIN',
                                     '--machine-config', str(tmp_path / 'missing.json')])
    monkeypatch.setattr(cli.Config, 'load', lambda *args: pytest.fail('MAIN configuration accessed'))
    assert cli.main() == 1
    assert 'restricted to DEV/HOM' in json.loads(capsys.readouterr().out)['error']
    assert list(tmp_path.iterdir()) == []


def test_foreign_paths_and_web_version_changes_require_operator(intent, monkeypatch):
    manager, value = intent
    monkeypatch.setattr(recovery.WorkerUpdate, 'advance_once', lambda *args: pytest.fail('Must not advance'))
    value['fromRecord']['accountingFile'] = str(manager.config.directory.parent / 'private.json')
    atomic_json(manager.config.directory / 'worker-update.json', value)
    assert recovery.reconcile_once(manager)['reason'] == 'invalid_journal'


def test_public_diagnostic_does_not_expose_admission_capability(tmp_path):
    control = Controller(tmp_path / 'worker-control')
    control.initialize('old')
    control.open('old')
    lease = control.reserve('job')
    atomic_json(tmp_path / 'worker-update.json', {'id': 'update', 'phase': 'blocked', 'fromInstanceId': 'old'})
    result = diag.public_snapshot(tmp_path)
    assert lease.token not in json.dumps(result)
    assert result['blockers'][0]['recordId']


def test_latest_cli_result_wins_over_old_console_snapshot(tmp_path):
    atomic_json(tmp_path / 'worker-update.json', {'id': 'update', 'phase': 'complete'})
    atomic_json(tmp_path / 'worker-recovery-status.json', {'outcome': 'complete', 'lastAttemptAt': 200})
    atomic_json(tmp_path / 'worker-recovery-monitor.json', {'lastAttemptAt': 100,
                'lastAttempt': {'outcome': 'pending', 'snapshotBlob': 'secret'}})
    snapshot = diag.public_snapshot(tmp_path, now=300)
    assert snapshot['recovery']['outcome'] == 'complete'
    assert 'secret' not in json.dumps(snapshot)


def test_storage_interruption_is_retried_without_operator_or_new_target(intent, monkeypatch):
    import errno
    manager, value = intent
    calls = []
    def advance(self, sha, run_id):
        calls.append(sha)
        if len(calls) == 1:
            raise OSError(errno.EINTR, 'local interruption')
    monkeypatch.setattr(recovery.WorkerUpdate, 'advance_once', advance)
    assert recovery.reconcile_once(manager, now=10)['reason'] == 'transient_storage'
    assert recovery.reconcile_once(manager, now=20)['outcome'] == 'pending'
    assert calls == ['bbbbbbbb', 'bbbbbbbb']


def test_new_generation_traffic_is_not_reported_as_drain_progress(intent, monkeypatch):
    manager, value = intent
    control = Controller(manager.config.directory / 'worker-control')
    control.initialize('old')
    control.open('old')
    old_job = control.reserve('old-job')
    monkeypatch.setattr(recovery.WorkerUpdate, 'advance_once', lambda *args: None)
    recovery.reconcile_once(manager, now=10)
    control.request('old')
    control.initialize('new', predecessor='old')
    control.open('new')
    new_job = control.reserve('new-job')
    assert recovery.reconcile_once(manager, now=20)['lastProgressAt'] is None
    old_job.close()
    assert recovery.reconcile_once(manager, now=30)['lastProgressAt'] == 30
    new_job.close()


def test_malformed_transaction_is_preserved_and_requires_operator(intent):
    manager, value = intent
    path = manager.config.directory / 'worker-update.json'
    path.write_text('["malformed"]')
    assert recovery.reconcile_once(manager)['outcome'] == 'needs_operator'
    assert path.read_text() == '["malformed"]'


@pytest.mark.parametrize('mode', ['stopped', 'dead-ready', 'changed-web'])
def test_unsafe_recovery_never_restarts_or_changes_destination(intent, monkeypatch, mode):
    manager, value = intent
    if mode == 'stopped':
        background = read_json(manager.config.directory / 'background.json')
        background['phase'] = 'stopped'
        atomic_json(manager.config.directory / 'background.json', background)
    if mode == 'changed-web':
        manager.read = lambda: {'active': 'A', 'slots': {'A': {'sha': 'aaaaaaaa'}}}
    calls = []
    def dead(*args):
        calls.append(1)
        raise RuntimeError('Background supervisor exited; inspect worker.log')
    monkeypatch.setattr(recovery.WorkerUpdate, 'advance_once', dead)
    assert recovery.reconcile_once(manager)['outcome'] == 'needs_operator'
    assert calls == ([1] if mode == 'dead-ready' else [])
    assert read_json(manager.config.directory / 'worker-update.json')['toSha'] == 'bbbbbbbb'
