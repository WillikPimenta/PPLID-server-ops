"""Operational summaries must never expose private worker update payloads."""
import json
import pytest

import server_ops as so


def test_worker_status_redacts_private_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(so, 'get_base_dir', lambda config: tmp_path)
    directory = tmp_path / 'deploy/MAIN/bluegreen'
    directory.mkdir(parents=True)
    (directory / 'state.json').write_text(json.dumps({'slots': {}, 'phase': 'idle'}))
    (directory / 'background.json').write_text(json.dumps({
        'sha': 'new', 'phase': 'running', 'supervisorControlFile': 'secret-path'}))
    (directory / 'worker-update.json').write_text(json.dumps({
        'phase': 'resuming', 'step': 'resuming', 'snapshot': 'protected-secret', 'awaitingResumeConfirmation': True,
        'pendingCommand': {'password': 'private'}, 'toSha': 'new'}))
    result = so.bluegreen_status({'MAIN': {'deployStrategy': 'blueGreen'}}, 'MAIN')
    assert result['background']['sha'] == 'new'
    assert result['workerUpdate']['phase'] == 'resuming'
    assert result['workerUpdate']['awaitingResumeConfirmation'] is True
    assert 'secret' not in json.dumps(result)
    assert 'password' not in json.dumps(result)


def test_bad_worker_journal_does_not_hide_healthy_web_state(tmp_path, monkeypatch):
    monkeypatch.setattr(so, 'get_base_dir', lambda config: tmp_path)
    directory = tmp_path / 'deploy/MAIN/bluegreen'
    directory.mkdir(parents=True)
    (directory / 'state.json').write_text(json.dumps({'slots': {}, 'phase': 'idle'}))
    (directory / 'worker-update.json').write_text('broken')
    result = so.bluegreen_status({'MAIN': {'deployStrategy': 'blueGreen'}}, 'MAIN')
    assert result['phase'] == 'idle'
    assert result['workerUpdate']['phase'] == 'unavailable'


@pytest.mark.parametrize('identity', [None, 123, 'a' * 32])
def test_schema_status_redacts_runtime_and_tolerates_invalid_identity(tmp_path, monkeypatch, identity):
    monkeypatch.setattr(so, 'get_base_dir', lambda config: tmp_path)
    directory = tmp_path / 'deploy/MAIN/bluegreen'
    directory.mkdir(parents=True)
    (directory / 'state.json').write_text(json.dumps({'slots': {}, 'phase': 'idle'}))
    (directory / 'schema-deploy.json').write_text(json.dumps({'id': identity, 'phase': 'migrating', 'runtime': 'private-secret'}))
    if isinstance(identity, str):
        runtime = directory / 'migration-operations' / identity
        runtime.mkdir(parents=True)
        (runtime / 'process.json').write_text(json.dumps({'phase': 'running', 'deadlineAt': 123, 'password': 'private-secret'}))
        (runtime / 'migration.json').write_text(json.dumps({'phase': 'applying', 'remaining': [{'name': 'lab.0001', 'private': 'secret'}]}))
    result = so.bluegreen_status({'MAIN': {'deployStrategy': 'blueGreen'}}, 'MAIN')
    assert result['phase'] == 'idle'
    assert 'secret' not in json.dumps(result)
    if isinstance(identity, str):
        assert result['schemaDeployment']['migrationsPending'] == ['lab.0001']
