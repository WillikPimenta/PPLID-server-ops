"""Synthetic artifacts only: no portal database or running service is touched."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from deploy import portal_release as notes
from deploy.bluegreen.manager import Manager
from deploy.bluegreen.store import atomic_json, read_json


FULL = 'abcdef1234567890abcdef1234567890abcdef12'


@pytest.fixture
def artifact(tmp_path):
    release = tmp_path / 'releases' / FULL[:8]
    (release / 'backend').mkdir(parents=True)
    atomic_json(release / 'meta.json', {'built': True, 'shaFull': FULL})
    atomic_json(release / 'frontend/dist/version.json', {'version': FULL[:8]})
    atomic_json(release / 'frontend/dist/portal-updates.json',
                {'schema_version': 1, 'version': FULL[:8], 'items': [{'id': 'existing-note'}]})
    return release, tmp_path


@pytest.mark.parametrize('version', [FULL[:8], FULL])
def test_publication_repetition_and_rollback_delegate_literal_version(artifact, monkeypatch, version):
    release, root = artifact
    atomic_json(release / 'frontend/dist/version.json', {'version': version})
    atomic_json(release / 'frontend/dist/portal-updates.json', {'schema_version': 1, 'version': version, 'items': []})
    calls = []
    def invoke(args, **kwargs):
        calls.append(args)
        assert args[0] == str(release / 'backend/.venv/Scripts/python.exe')
        assert args[args.index('--manifest') + 1] == str(release / 'frontend/dist/portal-updates.json')
        assert args[args.index('--environment') + 1] == 'HOM'
        assert args[args.index('--app-version') + 1] == version
        assert kwargs['cwd'] == release / 'backend'
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(notes.subprocess, 'run', invoke)
    for _ in range(2):
        assert notes.publish(release, 'HOM', root, FULL)['phase'] == 'published'
    # We always call the portal's idempotent command, including a known version.
    assert len(calls) == 2


@pytest.mark.parametrize('failure', ['command', 'timeout', 'missing', 'different-frontend', 'different-commit', 'health'])
def test_failure_is_pending_and_retry_needs_no_deploy(artifact, monkeypatch, failure):
    release, root = artifact
    original = (release / 'frontend/dist/portal-updates.json').read_bytes()
    calls = []
    def invoke(args, **kwargs):
        calls.append(args)
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(args, 120)
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(notes.subprocess, 'run', invoke)
    if failure == 'missing':
        (release / 'frontend/dist/portal-updates.json').unlink()
    if failure == 'different-frontend':
        atomic_json(release / 'frontend/dist/version.json', {'version': FULL})
    if failure == 'different-commit':
        atomic_json(release / 'meta.json', {'built': True, 'shaFull': 'b' * 40})
    def verify():
        if failure == 'health':
            raise RuntimeError('unhealthy')
    result = notes.publish(release, 'DEV', root, FULL, verify=verify)
    assert result['message'] == 'deploy concluído, notas pendentes'
    assert read_json(root / 'portal-release.json')['phase'] == 'pending'
    assert len(calls) == (1 if failure in ('command', 'timeout') else 0)
    (release / 'frontend/dist/portal-updates.json').write_bytes(original)
    atomic_json(release / 'frontend/dist/version.json', {'version': FULL[:8]})
    atomic_json(release / 'meta.json', {'built': True, 'shaFull': FULL})
    monkeypatch.setattr(notes.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=0))
    assert notes.publish(release, 'DEV', root, FULL)['phase'] == 'published'


def manager_stub(artifact, monkeypatch):
    release, root = artifact
    config = SimpleNamespace(root=root, directory=root / 'bluegreen', environment='HOM', admin_port=12345,
                             release=lambda sha: release)
    manager = Manager(config)
    state = {'phase': 'idle', 'active': 'A', 'slots': {'A': {'release': str(release), 'sha': FULL[:8], 'shaFull': FULL}},
             'runId': 'test-run', 'history': []}
    monkeypatch.setattr(manager, 'read', lambda: state)
    monkeypatch.setattr(manager, 'save', lambda *a, **k: None)
    monkeypatch.setattr(manager, 'healthy', lambda slot, **k: None)
    return manager, state


@pytest.mark.parametrize('blocked', ['phase', 'intent', 'maintenance', 'backgroundUpdateError', 'schema', 'workers'])
def test_retry_refuses_incomplete_deployment(artifact, monkeypatch, blocked):
    manager, state = manager_stub(artifact, monkeypatch)
    if blocked == 'phase':
        state['phase'] = 'observing'
    elif blocked in ('schema', 'workers'):
        filename = 'schema-deploy.json' if blocked == 'schema' else 'worker-update.json'
        atomic_json(manager.config.directory / filename, {'phase': 'publishing'})
    else:
        state[blocked] = 'unfinished'
    monkeypatch.setattr(notes, 'publish', lambda *a, **k: pytest.fail('publication before completion'))
    with pytest.raises(RuntimeError):
        manager.publish_portal_notes(strict=True)


def test_notes_failure_does_not_rollback_or_change_active_slot(artifact, monkeypatch):
    manager, state = manager_stub(artifact, monkeypatch)
    before = deepcopy(state['slots'])
    monkeypatch.setattr(notes.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1))
    monkeypatch.setattr(manager, 'abort_transition', lambda *a: pytest.fail('must not rollback'))
    assert manager.publish_portal_notes() is state
    assert state['active'] == 'A' and state['slots'] == before
    assert state['portalRelease']['phase'] == 'pending'
    assert read_json(manager.config.root / 'logs/runs/test-run/steps.json')[0]['status'] == 'warning'


def test_notes_guard_cannot_turn_completed_rollback_into_failure(artifact, monkeypatch):
    manager, state = manager_stub(artifact, monkeypatch)
    atomic_json(manager.config.directory / 'worker-update.json', {'phase': 'failed'})
    monkeypatch.setattr(notes.subprocess, 'run', lambda *a, **k: pytest.fail('incomplete workers must not publish'))
    assert manager.publish_portal_notes(state) is state
    assert state['phase'] == 'idle' and state['portalRelease']['phase'] == 'pending'


def test_runner_loads_destination_env_and_invokes_manage(tmp_path):
    """Execute a fake manage.py, not Django: proves cwd, settings and env isolation."""
    release, runtime = tmp_path / 'app', tmp_path / 'runtime'
    backend = release / 'backend'
    backend.mkdir(parents=True)
    runtime.mkdir()
    (backend / '.env').write_text('DATABASE_NAME=synthetic_hom\nPPLID_ENVIRONMENT=DEV\n', encoding='utf-8')
    # Minimal stand-in for django-environ; never import portal settings or a driver.
    (backend / 'environ.py').write_text(
        'import os\nclass Env:\n @staticmethod\n def read_env(path, overwrite=False):\n'
        '  for line in path.read_text().splitlines():\n'
        '   if "=" in line:\n    k,v=line.split("=",1); os.environ[k]=v\n', encoding='utf-8')
    output = tmp_path / 'result.json'
    (backend / 'manage.py').write_text(
        'import json, os, sys\nfrom pathlib import Path\n'
        f'Path({str(output)!r}).write_text(json.dumps({{"argv":sys.argv,"cwd":os.getcwd(),'
        '"db":os.environ["DATABASE_NAME"],"env":os.environ["PPLID_ENVIRONMENT"],'
        '"settings":os.environ["DJANGO_SETTINGS_MODULE"],"web":os.environ["PPLID_WEB_ONLY"]}))', encoding='utf-8')
    runner = Path(notes.__file__).with_name('portal_release_runner.py')
    env = dict(__import__('os').environ, PYTHONPATH=str(backend), DATABASE_NAME='wrong_parent_database')
    subprocess.run([sys.executable, str(runner), '--release', str(release), '--runtime', str(runtime),
                    '--environment', 'HOM', '--manifest', str(release / 'frontend/dist/portal-updates.json'),
                    '--app-version', FULL[:8]], check=True, env=env, capture_output=True)
    value = json.loads(output.read_text())
    assert value['db'] == 'synthetic_hom' and value['env'] == 'HOM'
    assert value['settings'] == 'config.settings' and value['web'] == '1'
    assert Path(value['cwd']) == backend
    assert value['argv'][1] == 'publish_portal_release'
    assert value['argv'][-3:] == ['--app-version', FULL[:8], '--skip-checks']


@pytest.mark.parametrize('path', ['promote', 'same-release', 'schema', 'health-failure', 'workers-failure', 'rollback'])
def test_real_manager_entry_points_publish_only_after_success(artifact, monkeypatch, path):
    from deploy.bluegreen.schema_deploy import SchemaDeploy
    from deploy.bluegreen.worker_update import WorkerUpdate
    manager, state = manager_stub(artifact, monkeypatch)
    events = []
    target = deepcopy(state['slots']['A'])
    if path != 'same-release':
        state['slots']['A']['sha'] = 'b' * 8
        state['slots']['A']['shaFull'] = 'b' * 40
    def save(state, phase=None):
        if phase:
            state['phase'] = phase
    monkeypatch.setattr(manager, 'save', save)
    monkeypatch.setattr(manager, 'resources', lambda: None)
    monkeypatch.setattr(manager, 'contract', lambda *a: FULL)
    monkeypatch.setattr(manager, 'cancelled', lambda: None)
    monkeypatch.setattr(SchemaDeploy, 'discover', lambda *a: ({'migrations': ['one'] if path == 'schema' else []}, artifact[1]))
    def schema_execute(*a):
        events.extend(['schema-complete', 'switched', 'healthy', 'workers-complete'])
        state['slots']['A'] = target
        return state
    monkeypatch.setattr(SchemaDeploy, 'execute', schema_execute)
    monkeypatch.setattr(WorkerUpdate, 'rotate', lambda *a, **k: events.append('workers-drained'))
    def start(state, name, sha):
        state['slots'][name] = target
        return target
    monkeypatch.setattr(manager, 'start_slot', start)
    def reload(state, name):
        state['active'] = name
        events.append('switched')
    monkeypatch.setattr(manager, 'reload', reload)
    monkeypatch.setattr(manager, 'wait_ready', lambda *a: None)
    def observe(*a):
        if path == 'health-failure':
            raise RuntimeError('health failed')
        events.append('healthy')
    monkeypatch.setattr(manager, 'observe', observe)
    monkeypatch.setattr(manager, 'sync_legacy', lambda *a: None)
    monkeypatch.setattr(manager, 'abort_transition', lambda *a: events.append('aborted'))
    def workers(state, *a):
        if path == 'workers-failure':
            raise RuntimeError('workers failed')
        events.append('workers-complete')
        return state
    monkeypatch.setattr(manager, 'update_workers', workers)
    def publish(*a, **k):
        events.append('notes')
        return {'phase': 'published', 'message': 'published'}
    monkeypatch.setattr(notes, 'publish', publish)
    if path == 'rollback':
        state.update(previous='B')
        state['slots']['B'] = target
        manager.rollback()
    elif path.endswith('failure'):
        with pytest.raises(RuntimeError):
            manager.promote(FULL[:8], 'order')
        assert 'notes' not in events
        return
    else:
        manager.promote(FULL[:8], 'order')
    assert events[-1] == 'notes'
    if path != 'same-release':
        assert events.index('switched') < events.index('healthy') < events.index('notes')
    if path != 'rollback':
        assert events.index('workers-complete') < events.index('notes')
