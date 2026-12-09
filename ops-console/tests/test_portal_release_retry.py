import json
import server_ops as ops


def test_retry_uses_only_the_notes_script_and_returns_public_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, 'get_base_dir', lambda cfg: tmp_path)
    monkeypatch.setattr(ops, 'require_env_enabled', lambda *a: None)
    monkeypatch.setattr(ops, 'is_deploy_busy', lambda *a: False)
    receipt = tmp_path / 'deploy/HOM/portal-release.json'
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({'phase': 'pending', 'message': 'pending', 'private': 'hidden'}))
    calls = []
    def run(script, args, **kwargs):
        calls.append((script, args, kwargs))
        return {'ok': False, 'exitCode': 1}
    monkeypatch.setattr(ops, 'run_powershell', run)
    result = ops.action_retry_portal_release({}, 'HOM')
    assert result['portalRelease']['phase'] == 'pending'
    assert 'private' not in result['portalRelease']
    assert calls == [(tmp_path / 'ops/deploy/retry_portal_release.ps1', ['-Environment', 'HOM'], {'timeout': 180})]
    monkeypatch.setattr(ops, 'is_deploy_busy', lambda *a: True)
    assert not ops.action_retry_portal_release({}, 'HOM')['ok']
    assert len(calls) == 1
