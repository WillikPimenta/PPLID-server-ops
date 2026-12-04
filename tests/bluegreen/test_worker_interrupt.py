import os
import subprocess
import sys
import time

import pytest

from deploy.bluegreen import worker_protocol as protocol, worker_interrupt
from deploy.bluegreen.store import read_json


def test_close_creation_timestamp_is_still_a_different_process(monkeypatch):
    from types import SimpleNamespace
    from deploy.bluegreen import processes
    monkeypatch.setattr(processes.psutil, 'Process', lambda pid: SimpleNamespace(create_time=lambda: 10.001))
    assert processes.owned({'pid': 100, 'created': 10.0}) is None


@pytest.mark.skipif(os.name != 'nt', reason='Windows containment test')
def test_authorized_interrupt_kills_only_contained_old_tree(tmp_path, monkeypatch):
    control = protocol.Controller(tmp_path / 'control', 'old')
    control.initialize('old')
    control.open('old')
    monkeypatch.setenv('PPLID_WORKER_CONTROL_DIR', str(control.root))
    monkeypatch.setenv('PPLID_WORKER_OWNER', 'old')
    monkeypatch.setattr(worker_interrupt, 'controller', lambda *args: control)
    unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'],
                                 creationflags=subprocess.CREATE_NO_WINDOW)
    child = protocol.popen([sys.executable, '-c',
        'import subprocess,sys,time;subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"]);time.sleep(60)'],
        _kind='db-sync-lane:high')
    try:
        unit = read_json(next(control.units.glob('*.json')))
        with pytest.raises(RuntimeError, match='Reused PID'):
            worker_interrupt.terminate_job(unit['jobName'], {**unit['child'], 'created': unit['child']['created'] - 1})
        assert child.poll() is None
        control.request('old')
        transaction = {'id': 'a' * 32, 'fromInstanceId': 'old', 'interruptAuthorizedAt': 'explicit',
                       'fromRecord': {'release': 'synthetic', 'workerControlDir': str(control.root)}}
        worker_interrupt.interrupt_generation(type('Manager', (), {})(), transaction)
        child.wait(timeout=10)
        assert child._pplid_drain_complete.wait(10)
        assert not list(control.units.glob('*.json'))
        assert unrelated.poll() is None
        transaction.pop('interruptAuthorizedAt')
        with pytest.raises(RuntimeError, match='not authorized'):
            worker_interrupt.interrupt_generation(None, transaction)
    finally:
        if child.poll() is None:
            unit = read_json(next(control.units.glob('*.json')))
            worker_interrupt.terminate_job(unit['jobName'], unit['child'])
            child.wait(timeout=10)
        unrelated.terminate()
        unrelated.wait(timeout=10)
