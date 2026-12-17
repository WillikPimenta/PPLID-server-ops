import urllib.error
import urllib.request
from pathlib import Path

import pytest

from deploy.bluegreen import schema_deploy
from deploy.bluegreen.store import atomic_json, read_json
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


def test_failed_rehearsal_leaves_old_web_and_workers_untouched(laboratory, make_release, monkeypatch):
    config, manager, _ = laboratory
    old, new = make_release(config, 'a'), make_release(config, 'b')
    manager.prepare(old)
    manager.activate()
    before = manager.read()
    config.bg['migrations'] = {'rehearsal': {'port': 55467, 'user': 'trial', 'template': 'sanitized'}}
    plan = {'migrations': [{'name': 'lab.schema'}], 'clusterIdentity': 'source', 'appliedHistory': 'history'}

    def migrate(_manager, _sha, runtime, *, plan_only=False, rehearsal=None, **kwargs):
        if plan_only:
            return plan
        assert rehearsal and kwargs['expected_plan'] == plan
        with fetch(config) as response:
            assert response.status == 200
        runtime.mkdir(parents=True)
        (runtime / 'migrations.log').write_text('simulated rehearsal SQL error', encoding='utf-8')
        raise RuntimeError('simulated rehearsal SQL error')

    monkeypatch.setattr(schema_deploy, 'run', migrate)
    monkeypatch.setattr(WorkerUpdate, 'rotate', lambda *a, **k: pytest.fail('workers drained before rehearsal passed'))
    with pytest.raises(RuntimeError, match='falhou antes da manutenção'):
        manager.promote(new, 'rehearsal-failed')
    assert manager.read() == before
    assert not (config.directory / 'schema-deploy.json').exists()
    logs = config.root / 'logs/runs/rehearsal-failed'
    assert 'rehearsal SQL error' in (logs / 'migration-rehearsal.log').read_text(encoding='utf-8')
    assert {row['id']: row['status'] for row in read_json(logs / 'steps.json')}['migration_rehearsal'] == 'error'


@pytest.mark.parametrize('verified', [True, False])
def test_schema_failure_restores_previous_web_only_if_plan_and_history_match(laboratory, make_release, monkeypatch, verified):
    config, manager, _ = laboratory
    old, new = make_release(config, 'a'), make_release(config, 'b')
    manager.prepare(old)
    manager.activate()
    database = {'databaseIdentity': 'identity', 'databaseBinding': 'binding',
                'clusterIdentity': 'cluster', 'appliedHistory': 'history'}
    migrations = [{'name': 'lab.add_field', 'sha256': 'hash', 'retrySafe': True}]
    plan = {'sha': new, 'migrations': migrations, **database}

    def migrate(_manager, _sha, runtime, *, plan_only=False):
        if plan_only:
            if runtime.name == 'rollback-check' and not verified:
                return {**plan, 'appliedHistory': 'changed'}
            return plan
        runtime = Path(runtime)
        runtime.mkdir(parents=True, exist_ok=True)
        atomic_json(runtime / 'migration.json', {'phase': 'unchanged', 'sha': new, 'database': database,
                                                  'remaining': migrations})
        atomic_json(runtime / 'process.json', {'phase': 'failed', 'sha': new})
        raise RuntimeError('simulated production migration failure')

    monkeypatch.setattr(schema_deploy, 'run', migrate)
    with pytest.raises(RuntimeError, match='previous release' if verified else 'simulated production'):
        manager.promote(new, 'rollback-proof')
    state = manager.read()
    journal = read_json(config.directory / 'schema-deploy.json')
    if verified:
        assert state['slots'][state['active']]['sha'] == old
        assert journal['phase'] == 'complete' and journal['rollback']['webSha'] == old
        assert state['phase'] == 'idle' and 'maintenance' not in state
        with fetch(config) as response:
            assert response.status == 200
    else:
        assert state['phase'] == 'recovery-required' and state['maintenance']
        assert journal['phase'] == 'migrating' and 'rollback' not in journal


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
