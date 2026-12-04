from contextlib import contextmanager
import json

import pytest

from deploy.bluegreen import orphan_records as recovery, unit_evidence
from deploy.bluegreen.worker_protocol import Controller
from deploy.bluegreen.store import atomic_json, read_json


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    control = Controller(tmp_path / 'control')
    control.initialize('generation')
    control.open('generation')
    token = 'a' * 32
    path = control.units / (token + '.json')
    unit = {'token': token, 'kind': 'db-sync-lane:quality', 'instanceId': 'generation',
            'owner': {'pid': 100, 'created': 1.}, 'child': {'pid': 101, 'created': 2.},
            'accountingReady': True, 'jobName': 'Local\\PPLID-worker-' + token}
    atomic_json(path, unit)
    monkeypatch.setattr(unit_evidence, 'ended', lambda identity: True)
    monkeypatch.setattr(unit_evidence, '_named_job_active', lambda name: 0)

    class Queue:
        idle = True

        @contextmanager
        def probe(self, lane, execution):
            assert lane == 'quality'
            yield {'idle': self.idle, 'evidence': ['lane and database checked']}
    return control, path, unit, Queue()


def request(control, queue):
    row = recovery.execute(control, queue, environment='DEV', operator='admin')['records'][0]
    return {'recordId': row['recordId'], 'fingerprint': row['fingerprint'], 'commandId': 'b' * 32}


def test_archive_preserves_original_bytes_and_is_idempotent(scenario):
    control, path, unit, queue = scenario
    original = path.read_bytes()
    body = request(control, queue)
    result = recovery.execute(control, queue, environment='DEV', operator='admin', body=body)
    assert result['result'] == 'archived' and not path.exists()
    assert recovery.execute(control, queue, environment='DEV', operator='admin', body=body) == result
    archive = read_json(control.root / 'recovery' / (unit['token'] + '.json'))
    import base64
    assert base64.b64decode(archive['originalBase64']) == original
    repeated = {**body, 'commandId': 'c' * 32}
    assert recovery.execute(control, queue, environment='DEV', operator='other-admin', body=repeated)['result'] == 'already_archived'
    assert len(list((control.root / 'recovery').glob('*.json'))) == 1


@pytest.mark.parametrize('mode', ['live', 'unknown', 'occupied', 'changed', 'generation'])
def test_insufficient_or_changed_evidence_preserves_record(scenario, monkeypatch, mode):
    control, path, unit, queue = scenario
    body = request(control, queue)
    if mode == 'live':
        monkeypatch.setattr(unit_evidence, 'ended', lambda identity: False)
    elif mode == 'unknown':
        monkeypatch.setattr(unit_evidence, '_named_job_active', lambda name: None)
    elif mode == 'occupied':
        queue.idle = False
    elif mode == 'changed':
        unit['child']['created'] = 3.
        atomic_json(path, unit)
    else:
        state = control.read()
        state['instanceId'] = 'other'
        atomic_json(control.state, state)
    assert recovery.execute(control, queue, environment='DEV', operator='admin', body=body)['result'] == 'refused'
    assert path.exists()


def test_pid_reuse_alone_is_not_completion(scenario, monkeypatch):
    control, path, unit, queue = scenario
    monkeypatch.setattr(unit_evidence, '_named_job_active', lambda name: None)
    assert recovery.execute(control, queue, environment='DEV', operator='admin')['records'][0]['classification'] == 'suspect'


def test_missing_operator_cannot_archive(scenario):
    control, path, unit, queue = scenario
    with pytest.raises(ValueError):
        recovery.execute(control, queue, environment='DEV', operator='', body=request(control, queue))
    assert path.exists()


def test_interrupted_archive_can_complete_and_conflicting_command_cannot(scenario, monkeypatch):
    control, path, unit, queue = scenario
    body = request(control, queue)
    original = recovery.atomic_json

    def fail_after_archive(path, value):
        original(path, value)
        if path.parent == control.root / 'recovery':
            raise OSError('crash after archive write')
    monkeypatch.setattr(recovery, 'atomic_json', fail_after_archive)
    with pytest.raises(OSError):
        recovery.execute(control, queue, environment='DEV', operator='admin', body=body)
    assert path.exists()
    monkeypatch.setattr(recovery, 'atomic_json', original)
    assert recovery.execute(control, queue, environment='DEV', operator='admin', body=body)['result'] == 'archived'
    with pytest.raises(ValueError):
        recovery.execute(control, queue, environment='DEV', operator='other-admin', body=body)
