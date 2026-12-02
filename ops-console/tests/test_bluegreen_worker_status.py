"""Operational summaries must never expose private worker update payloads."""
import json

import server_ops as so


def test_worker_status_redacts_private_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(so, 'get_base_dir', lambda config: tmp_path)
    directory = tmp_path / 'deploy/MAIN/bluegreen'
    directory.mkdir(parents=True)
    (directory / 'state.json').write_text(json.dumps({'slots': {}, 'phase': 'idle'}))
    (directory / 'background.json').write_text(json.dumps({
        'sha': 'new', 'phase': 'running', 'supervisorControlFile': 'secret-path'}))
    (directory / 'worker-update.json').write_text(json.dumps({
        'phase': 'blocked', 'step': 'quiescing', 'snapshot': 'protected-secret',
        'pendingCommand': {'password': 'private'}, 'toSha': 'new'}))
    result = so.bluegreen_status({'MAIN': {'deployStrategy': 'blueGreen'}}, 'MAIN')
    assert result['background']['sha'] == 'new'
    assert result['workerUpdate']['phase'] == 'blocked'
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
