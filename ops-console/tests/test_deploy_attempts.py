from types import SimpleNamespace
from unittest.mock import patch

import psutil
import pytest

import server_attempts
from deploy.bluegreen.store import atomic_json, read_json


def test_console_modules_import_without_repository_in_pythonpath(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    code = ('import sys\nfrom pathlib import Path\nroot=Path(' + repr(str(root)) + ')\n'
        + "sys.path=[p for p in sys.path if Path(p).resolve()!=root]\n"
        + "sys.path[:0]=[str(root/'ops-console'),str(root/'lib')]\nimport server_attempts,server_orphan_records\n")
    result = subprocess.run([sys.executable, '-c', code], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH': ''}, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('state', ['alive', 'dead', 'reused', 'denied'])
def test_lost_controller_reconciliation_does_not_touch_work(tmp_path, monkeypatch, state):
    monkeypatch.setattr(server_attempts.server_ops, 'get_base_dir', lambda config: tmp_path)
    path = tmp_path / 'deploy/DEV/deploy-state.json'
    path.parent.mkdir(parents=True)
    atomic_json(path, {'attemptRunning': True, 'status': 'running', 'executor': {'pid': 999, 'created': 1.}})
    if state == 'dead':
        process = patch('psutil.Process', side_effect=psutil.NoSuchProcess(999))
    elif state == 'denied':
        process = patch('psutil.Process', side_effect=psutil.AccessDenied(999))
    else:
        process = patch('psutil.Process', return_value=SimpleNamespace(create_time=lambda: 1. if state == 'alive' else 2.))
    with process:
        server_attempts.reconcile({'DEV': {'enabled': True}, 'MAIN': {'enabled': False}, 'HOM': {'enabled': False}})
    value = read_json(path)
    assert value['attemptRunning'] is (state in ('alive', 'denied'))
    if state in ('dead', 'reused'):
        assert value['attemptResult'] == 'controller_lost'
