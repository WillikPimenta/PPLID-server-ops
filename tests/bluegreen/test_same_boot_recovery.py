"""Real orphan tree proves why a dead supervisor PID alone is insufficient."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from deploy.bluegreen import processes
from deploy.bluegreen.orphan_recovery import recover_same_boot
from deploy.bluegreen.store import utc, atomic_json, read_json
from deploy.bluegreen.worker_protocol import Controller
from test_worker_drain import until


@pytest.mark.skipif(os.name != 'nt', reason='Windows descendant accounting')
def test_same_boot_orphan_waits_for_descendant_then_recovers_idempotently(tmp_path):
    instance = 'abc123'
    control = Controller(tmp_path / 'control')
    control.initialize(instance)
    running, finish = tmp_path / 'running', tmp_path / 'finish'
    child = 'from pathlib import Path;import sys,time;Path(sys.argv[1]).touch();\nwhile not Path(sys.argv[2]).exists():time.sleep(.05)'
    owner = '''from deploy.bluegreen.worker_protocol import Controller
import sys,subprocess,os,time
from pathlib import Path
c=Controller(sys.argv[1]);c.open('abc123');c.reserve('interrupted-thread')
subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[3],sys.argv[4]])
while not Path(sys.argv[3]).exists():time.sleep(.02)
os._exit(0)
'''
    record = {'protocol': 'worker-drain-v1', 'instanceId': instance, 'sha': 'aaaaaaa',
              'startedAt': utc(), 'process': None, 'phase': 'starting',
              'jobName': 'Local\\PPLID-supervisor-' + instance,
              'accountingFile': str(tmp_path / 'accounting.json'),
              'stoppedFile': str(tmp_path / 'stopped.json')}
    def bound(identity): record.update(process=identity, accountingReady=True)
    process = processes.launch([sys.executable, '-c', owner, str(control.root), child, str(running), str(finish)],
                               tmp_path / 'owner.log', job_name=record['jobName'], bound=bound,
                               accounting_path=Path(record['accountingFile']))
    try:
        assert process.wait(timeout=10) == 0
        until(running.exists)
        with pytest.raises(RuntimeError, match='descendants'):
            recover_same_boot(record, control)
        assert control.status()['units']
        finish.touch()
        def recovered():
            try:
                recover_same_boot(record, control)
                return True
            except RuntimeError as error:
                assert 'descendants' in str(error)
                return False
        until(recovered)
        evidence = read_json(control.root / 'recovery' / (instance + '-same-boot.json'))
        assert len(evidence['units']) == 1
        assert recover_same_boot(record, control)['phase'] == 'stopped'
        assert control.status()['units'] == []
        assert read_json(Path(record['stoppedFile']))['drained']
    finally:
        finish.touch()


@pytest.mark.parametrize('stage', [1, 2, 3, 4])
def test_same_boot_recovery_resumes_after_each_write(tmp_path, monkeypatch, stage):
    from deploy.bluegreen import orphan_recovery as recovery, worker_protocol
    control = Controller(tmp_path / 'control')
    control.initialize('abc123')
    control.open('abc123')
    lease = control.reserve('interrupted')
    identity = {'pid': 9999, 'created': 1}
    state = control.read()
    state['owner'] = identity
    atomic_json(control.state, state)
    unit = read_json(lease.path)
    unit['owner'] = identity
    atomic_json(lease.path, unit)
    record = {'instanceId': 'abc123', 'sha': 'aaaaaaa', 'process': identity,
              'accountingReady': True, 'jobName': 'Local\\PPLID-supervisor-abc123',
              'stoppedFile': str(tmp_path / 'stopped.json')}
    def absent(pid): raise recovery.psutil.NoSuchProcess(pid)
    monkeypatch.setattr(recovery.psutil, 'Process', absent)
    monkeypatch.setattr(worker_protocol, '_named_job_active', lambda name: 0)
    original = recovery.atomic_json
    count = 0
    def interrupted(path, value):
        nonlocal count
        count += 1
        if count == stage: raise OSError('interruption')
        original(path, value)
    monkeypatch.setattr(recovery, 'atomic_json', interrupted)
    with pytest.raises(OSError): recover_same_boot(record, control)
    monkeypatch.setattr(recovery, 'atomic_json', original)
    assert recover_same_boot(record, control)['phase'] == 'stopped'
    evidence = read_json(control.root / 'recovery/abc123-same-boot.json')
    assert evidence['units'][lease.token + '.json'] == unit


def test_missing_job_name_without_witness_is_not_proof(tmp_path, monkeypatch):
    from deploy.bluegreen import orphan_recovery as recovery, worker_protocol
    control = Controller(tmp_path / 'control')
    control.initialize('abc123')
    record = {'instanceId': 'abc123', 'sha': 'aaaaaaa', 'process': {'pid': 9999, 'created': 1},
              'accountingReady': True, 'jobName': 'Local\\PPLID-supervisor-abc123',
              'accountingFile': str(tmp_path / 'missing.json'), 'stoppedFile': str(tmp_path / 'stopped.json')}
    def absent(pid): raise recovery.psutil.NoSuchProcess(pid)
    monkeypatch.setattr(recovery.psutil, 'Process', absent)
    monkeypatch.setattr(worker_protocol, '_named_job_active', lambda name: None)
    with pytest.raises(RuntimeError, match='accounting unavailable'):
        recover_same_boot(record, control)
    assert not Path(record['stoppedFile']).exists()
    atomic_json(Path(record['accountingFile']), {'complete': True, 'jobName': record['jobName'],
                                               'root': {'pid': 9999, 'created': 2}})
    with pytest.raises(RuntimeError, match='identity mismatch'):
        recover_same_boot(record, control)
    assert not Path(record['stoppedFile']).exists()
