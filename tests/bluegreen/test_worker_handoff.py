"""Fault injection for overlapping generations, isolated files and processes."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from deploy.bluegreen import worker_protocol as drain
from deploy.bluegreen import orphan_recovery
from deploy.bluegreen.store import atomic_json, read_json
from test_worker_drain import until


def test_ready_successor_accepts_work_while_predecessor_retains_long_job(tmp_path):
    old = drain.Controller(tmp_path, 'old')
    new = drain.Controller(tmp_path, 'new')
    old.initialize('old')
    old.open('old')
    long = old.reserve('long-job')
    sla = old.reserve('controle-sla-service', unique=True)
    old.request('old')
    new.initialize('new', predecessor='old')
    # A staged candidate has no admission before readiness.
    with pytest.raises(drain.AdmissionClosed):
        new.reserve('premature')
    new.open('new')
    assert old.requested() and not new.requested()
    with new.reserve('new-job'):
        assert len(new.status()['units']) == 3
    with pytest.raises(drain.AdmissionClosed):
        old.reserve('late-job')
    with pytest.raises(drain.AdmissionClosed):
        new.reserve('controle-sla-service', unique=True)
    sla.close()
    with new.reserve('controle-sla-service', unique=True):
        assert any(u['kind'] == 'long-job' for u in new.status()['units'])
    long.close()
    old.confirm_stopped('old')
    old.confirm_stopped('old')
    assert new.status()['phase'] == 'open'


def test_failed_candidate_never_opens_and_can_be_replaced(tmp_path):
    old = drain.Controller(tmp_path, 'old')
    old.initialize('old')
    old.open('old')
    job = old.reserve('job')
    old.request('old')
    old.initialize('failed', predecessor='old')
    old.request('failed')
    old.confirm_stopped('failed')
    old.initialize('retry', predecessor='old')
    new = drain.Controller(tmp_path, 'retry')
    new.open('retry')
    assert old.requested()
    job.close()
    old.confirm_stopped('old')


@pytest.mark.skipif(os.name != 'nt', reason='Real Windows Job Object accounting')
def test_cancelled_child_releases_process_and_nested_execution_records(tmp_path, monkeypatch):
    root = tmp_path / 'control'
    control = drain.Controller(root, 'supervisor')
    control.initialize('supervisor')
    control.open('supervisor')
    monkeypatch.setenv('PPLID_WORKER_CONTROL_DIR', str(root))
    monkeypatch.setenv('PPLID_WORKER_OWNER', 'supervisor')
    marker = tmp_path / 'running'
    script = '''from deploy.bluegreen import worker_protocol as d
from pathlib import Path
import sys,time
@d.managed
def work():
    with d.cycle('bi-job') as admitted:
        assert admitted
        Path(sys.argv[1]).touch()
        while True: time.sleep(.1)
work()
'''
    process = drain.popen([sys.executable, '-c', script, str(marker)], _kind='queue:high', _unique=True,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        until(marker.exists)
        assert len(control.status()['units']) == 2
        process.terminate()  # Explicit local test cancellation, not deploy behavior.
        process.wait(timeout=10)
        until(lambda: len(control.status()['units']) == 1)
        control.recover_finished('supervisor')
        assert control.status()['units'] == []
        assert control.recover_finished('supervisor') == []
        evidence = list((root / 'recovery').glob('*.json'))
        assert evidence and any(read_json(p)['unit']['kind'] == 'bi-job' for p in evidence)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


def test_reused_pid_and_interrupted_recovery_preserve_original_evidence(tmp_path, monkeypatch):
    control = drain.Controller(tmp_path, 'owner')
    control.initialize('owner')
    control.open('owner')
    lease = control.reserve('queue:low')
    unit = read_json(lease.path)
    unit.update(child={'pid': 99991, 'created': 123}, accountingReady=True,
                jobName='Local\\PPLID-worker-' + lease.token)
    atomic_json(lease.path, unit)
    class Reused:
        def create_time(self): return 456
    import psutil
    monkeypatch.setattr(psutil, 'Process', lambda pid: Reused())
    monkeypatch.setattr(drain, '_named_job_active', lambda name: 0)
    original = Path.unlink
    failed = False
    def interrupt(path, *args, **kwargs):
        nonlocal failed
        if path == lease.path and not failed:
            failed = True
            raise OSError('interrupted after evidence')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', interrupt)
    with pytest.raises(OSError, match='interrupted'):
        control.recover_finished('owner')
    assert read_json(tmp_path / 'recovery' / (lease.token + '.json'))['unit'] == unit
    assert control.recover_finished('owner') == [lease.token]
    assert control.recover_finished('owner') == []
    lease.close()


def test_legacy_missing_binding_and_live_descendants_remain_blockers(tmp_path, monkeypatch):
    control = drain.Controller(tmp_path)
    control.initialize('owner')
    control.open('owner')
    lease = control.reserve('legacy-process')
    assert control.recover_finished('owner') == []
    lease.evidence(accountingReady=True, jobName='Local\\PPLID-worker-' + lease.token)
    monkeypatch.setattr(drain, '_named_job_active', lambda name: 1)
    assert control.recover_finished('owner') == []
    assert lease.path.exists()
    def denied(name): raise PermissionError('accounting inaccessible')
    monkeypatch.setattr(drain, '_named_job_active', denied)
    with pytest.raises(PermissionError): control.recover_finished('owner')
    assert lease.path.exists()
