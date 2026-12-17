import urllib.error
import urllib.request

import pytest

from deploy.bluegreen import schema_deploy
from deploy.bluegreen.store import read_json
from deploy.bluegreen import processes
from deploy.bluegreen.worker_update import WorkerUpdate


def fetch(config):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(f'http://127.0.0.1:{config.backend_port}/', timeout=4)


def test_automatic_maintenance_preserves_proxy_and_recovers_after_migration_failure(laboratory, make_release, monkeypatch):
    config, manager, _ = laboratory
    old, new = make_release(config, 'a'), make_release(config, 'b')
    manager.prepare(old)
    manager.activate()
    proxy = manager.read()['proxy']
    blocked = True

    def migrate(manager, sha, runtime, *, plan_only=False):
        if plan_only:
            return {'migrations': [{'name': 'lab.0002', 'sha256': 'synthetic'}]}
        assert processes.owned(proxy)
        with pytest.raises(urllib.error.HTTPError) as response:
            fetch(config)
        assert response.value.code == 503
        assert response.value.headers['Retry-After'] == '30'
        if blocked:
            raise RuntimeError('simulated migration failure')
        return {'phase': 'complete'}
    monkeypatch.setattr(schema_deploy, 'run', migrate)
    with pytest.raises(RuntimeError, match='simulated migration failure'):
        manager.promote(new, 'schema-test')
    state = manager.read()
    assert state['phase'] == 'recovery-required' and state['maintenance']
    assert processes.owned(proxy)
    assert read_json(config.directory / 'schema-deploy.json')['phase'] == 'migrating'
    blocked = False
    manager.recover()
    state = manager.read()
    assert state['phase'] == 'idle' and 'maintenance' not in state
    assert state['slots'][state['active']]['sha'] == new
    assert state['proxy'] == proxy and processes.owned(proxy)
    assert read_json(config.directory / 'schema-deploy.json')['phase'] == 'complete'


def test_already_target_web_with_no_pending_schema_preserves_slot_and_proxy(laboratory, make_release):
    config, manager, _ = laboratory
    sha = make_release(config, 'a')
    manager.prepare(sha)
    manager.activate()
    before = manager.read()
    manager.promote(sha, 'same-sha')
    after = manager.read()
    assert after['slots'] == before['slots']
    assert after['proxy'] == before['proxy']
    assert not (config.directory / 'schema-deploy.json').exists()


def test_schema_deploy_publishes_when_worker_resume_is_blocked(laboratory, make_release, monkeypatch):
    config, manager, _ = laboratory
    old, new = make_release(config, 'a'), make_release(config, 'b')
    manager.prepare(old)
    manager.activate()
    monkeypatch.setattr(schema_deploy, 'run', lambda *args, **kwargs:
                        {'migrations': [{'name': 'lab.schema'}]} if kwargs.get('plan_only') else {'phase': 'complete'})
    resume_blocked = True

    def rotate(updater, sha, run_id, *, drain_only=False, **kwargs):
        if not drain_only and resume_blocked:
            updater.save({'toSha': sha, 'runId': run_id}, 'blocked')
            raise RuntimeError('Robot configuration changed during update')
        if not drain_only:
            updater.save({'toSha': sha, 'runId': run_id}, 'complete')
        return {'phase': 'complete'}

    monkeypatch.setattr(WorkerUpdate, 'rotate', rotate)
    state = manager.promote(new, 'worker-blocked')
    assert state['phase'] == 'idle' and 'maintenance' not in state
    assert state['slots'][state['active']]['sha'] == new
    assert state['backgroundUpdateError']
    assert read_json(config.directory / 'schema-deploy.json')['phase'] == 'complete'
    assert read_json(config.directory / 'worker-update.json')['phase'] == 'blocked'
    steps = read_json(config.root / 'logs/runs/worker-blocked/steps.json')
    assert next(row for row in steps if row['id'] == 'supervisor_update')['status'] == 'warning'
    resume_blocked = False
    assert 'backgroundUpdateError' not in manager.recover()


def test_publication_health_failure_restores_maintenance_and_reuses_target(laboratory, make_release, monkeypatch):
    config, manager, _ = laboratory
    old, new = make_release(config, 'c'), make_release(config, 'd')
    manager.prepare(old)
    manager.activate()
    monkeypatch.setattr(schema_deploy, 'run', lambda *args, **kwargs:
                        {'migrations': [{'name': 'lab.schema'}]} if kwargs.get('plan_only') else {'phase': 'complete'})
    healthy = manager.healthy
    fail = True

    def check(slot, *, public=False):
        if fail and public and slot['sha'] == new:
            raise RuntimeError('publication health response lost')
        return healthy(slot, public=public)
    monkeypatch.setattr(manager, 'healthy', check)
    with pytest.raises(RuntimeError, match='publication health response lost'):
        manager.promote(new, 'publication-retry')
    state = manager.read()
    identity = state['slots'][state['active']]['process']
    assert state['maintenance']
    with pytest.raises(urllib.error.HTTPError) as response:
        fetch(config)
    assert response.value.code == 503
    fail = False
    manager.recover()
    assert manager.read()['slots'][manager.read()['active']]['process'] == identity
    assert manager.read()['phase'] == 'idle'
