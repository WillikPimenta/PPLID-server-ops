import json
from unittest.mock import Mock

import pytest
import server
import server_ops
import server_supervisor as supervisor


def test_manual_routes_are_authenticated():
    assert server.is_api_protected('/api/v1/supervisor/MAIN')
    assert server.is_api_protected('/api/v1/actions/supervisor/MAIN')


def test_manual_request_requires_confirmation_and_deduplicates_per_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(server_ops, 'get_base_dir', lambda config: tmp_path)
    monkeypatch.setattr(server_ops, 'is_deploy_busy', lambda *args: False)
    monkeypatch.setattr(server_ops, 'uses_bluegreen', lambda *args: True)
    thread = Mock()
    monkeypatch.setattr(supervisor.threading, 'Thread', thread)
    config = {'MAIN': {'enabled': True}}
    supervisor._running.clear()
    try:
        body = {'operation': 'start', 'commandId': 'a' * 32}
        assert not supervisor.request(config, 'MAIN', body)['ok']
        body['confirmed'] = True
        assert supervisor.request(config, 'MAIN', body)['accepted']
        assert supervisor.request(config, 'MAIN', body)['accepted']
        assert thread.call_count == 1
        other = {**body, 'commandId': 'b' * 32}
        assert not supervisor.request(config, 'MAIN', other)['ok']
        status = supervisor.status(config, 'MAIN', body['commandId'])
        assert status['phase'] == 'queued' and 'expectedInstance' not in status
        # A bulk cancellation may supersede a restart waiting for long work.
        cancel = {'operation': 'cancel-all', 'commandId': 'd' * 32, 'confirmed': True}
        assert supervisor.request(config, 'MAIN', cancel)['accepted']
        assert not supervisor.request(config, 'MAIN', {**cancel, 'commandId': 'e' * 32})['ok']
    finally:
        supervisor._running.clear()


def test_public_action_status_never_exposes_private_state(tmp_path, monkeypatch):
    monkeypatch.setattr(server_ops, 'get_base_dir', lambda config: tmp_path)
    directory = tmp_path / 'deploy/DEV/bluegreen/supervisor-actions'
    directory.mkdir(parents=True)
    (directory / ('c' * 32 + '.json')).write_text(json.dumps({
        'id': 'c' * 32, 'phase': 'blocked', 'record': {'password': 'secret'}, 'privateError': 'private-path'}))
    assert 'secret' not in json.dumps(supervisor.status({}, 'DEV', 'c' * 32))
    with pytest.raises(ValueError):
        supervisor.status({}, 'DEV', '../anything')
