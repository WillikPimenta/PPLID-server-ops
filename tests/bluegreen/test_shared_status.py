"""Independent environments must preserve each other's shared status."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from deploy.bluegreen.manager import Manager
from deploy.bluegreen.store import atomic_json, read_json


def test_web_publication_keeps_running_pipeline_visible(tmp_path, monkeypatch):
    manager = object.__new__(Manager)
    manager.config = SimpleNamespace(base=tmp_path, root=tmp_path / 'deploy/MAIN', environment='MAIN')
    monkeypatch.setattr('deploy.bluegreen.manager.subprocess.run', lambda *args, **kwargs: SimpleNamespace(returncode=0))
    sha = '12345678'
    path = manager.config.root / 'deploy-state.json'
    state = {'phase': 'idle', 'active': 'A', 'slots': {
        'A': {'sha': sha, 'shaFull': sha * 5, 'release': str(tmp_path / 'release')},
    }}
    atomic_json(path, {'targetSha': sha, 'attemptRunning': True, 'status': 'validating'})
    manager.sync_legacy(state)
    legacy = read_json(path)
    assert legacy['activeSha'] == sha
    assert legacy['status'] == 'promoting'

    atomic_json(path, {**legacy, 'attemptRunning': False})
    manager.sync_legacy(state)
    assert read_json(path)['status'] == 'idle'


def test_concurrent_environment_status_updates_preserve_all_entries(tmp_path):
    script = r'''
from pathlib import Path
from types import SimpleNamespace
import subprocess, sys, time
from unittest.mock import patch
from deploy.bluegreen.manager import Manager
base=Path(sys.argv[1]); env=sys.argv[2]
manager=object.__new__(Manager)
manager.config=SimpleNamespace(base=base,root=base/'deploy'/env,environment=env)
state={'phase':'idle','active':'A','slots':{'A':{'sha':env,'shaFull':env,'release':str(base/env)}},'previous':None}
while not (base/'start').exists(): time.sleep(.01)
with patch('deploy.bluegreen.manager.subprocess.run',return_value=SimpleNamespace(returncode=0)):
    for i in range(10): manager.sync_legacy(state)
'''
    processes = [subprocess.Popen([sys.executable, '-c', script, str(tmp_path), env],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                 for env in ('MAIN', 'DEV', 'HOM')]
    try:
        (tmp_path / 'start').touch()
        for process in processes:
            out, err = process.communicate(timeout=45)
            assert process.returncode == 0, err.decode(errors='replace')
        status = json.loads((tmp_path / 'logs/deploy-status.json').read_text())
        assert set(status['environments']) == {'MAIN', 'DEV', 'HOM'}
        assert all(status['environments'][env]['deployedSha'] == env for env in ('MAIN', 'DEV', 'HOM'))
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
