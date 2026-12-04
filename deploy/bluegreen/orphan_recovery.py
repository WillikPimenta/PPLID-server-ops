"""Recover admission records from reboot or complete descendant accounting.

Legacy worker Job Objects are unnamed. Once their owner dies, a dead launcher
PID does not prove that its descendants exited. Same-boot crashes deliberately
remain blocked; neither leases nor database jobs are guessed away.
"""
from datetime import datetime
import math
from pathlib import Path

import psutil

from .store import atomic_json, read_json, utc


def recover_same_boot(record, control):
    """Held Job Object accounting or its receipt covers the whole launch tree.

    An absent launcher or stale heartbeat alone never authorizes cleanup.
    Legacy unnamed supervisor trees retain their evidence for inspection.
    """
    from .worker_protocol import _named_job_active
    instance = record['instanceId']
    name = 'Local\\PPLID-supervisor-' + instance
    if not record.get('accountingReady') or record.get('jobName') != name:
        raise RuntimeError('Same-boot descendant accounting unavailable; records preserved')
    identities = [record.get('process')]
    with control.lock():
        state = control.read()
        if instance not in [state['instanceId'], state.get('pendingInstance'), *state.get('drainingInstances', [])]:
            raise RuntimeError('Worker generation changed; records preserved')
        units = {}
        if state['instanceId'] == instance:
            identities.append(state.get('owner'))
        for path in control.units.glob('*.json'):
            unit = read_json(path)
            if unit.get('instanceId') != instance:
                continue
            if path.stem != unit.get('token'):
                raise RuntimeError('Malformed worker lease; records preserved')
            if unit.get('group') != instance and unit.get('owner') != state.get('owner'):
                # Web slots may launch work outside the supervisor's Job Object.
                # Their dead launchers do not establish descendant completion.
                external_name = unit.get('jobName')
                if (not unit.get('accountingReady') or
                        external_name != 'Local\\PPLID-worker-' + unit['token'] or
                        _named_job_active(external_name) != 0):
                    raise RuntimeError('External worker descendants unproven; records preserved')
            units[path.name] = unit
            identities.extend(unit.get(key) for key in ('owner', 'child', 'claimed'))
        for identity in identities:
            if identity is None:
                continue
            if type(identity.get('pid')) is not int or not isinstance(identity.get('created'), (int, float)):
                raise RuntimeError('Incomplete process identity; records preserved')
            try:
                if psutil.Process(identity['pid']).create_time() == identity['created']:
                    raise RuntimeError('Recorded worker process still exists; records preserved')
            except psutil.NoSuchProcess:
                pass
        active = _named_job_active(name)
        if active is None:
            receipt_path = Path(record.get('accountingFile', ''))
            if not receipt_path.is_file():
                raise RuntimeError('Descendant accounting unavailable; records preserved')
            receipt = read_json(receipt_path)
            root = record.get('process') or {}
            if (receipt.get('complete') is not True or receipt.get('jobName') != name or
                    receipt.get('root') != {key: root.get(key) for key in ('pid', 'created')}):
                raise RuntimeError('Descendant accounting identity mismatch; records preserved')
        elif active:
            raise RuntimeError('Worker descendants still exist; records preserved')
        evidence_path = control.root / 'recovery' / (instance + '-same-boot.json')
        if evidence_path.exists():
            evidence = read_json(evidence_path)
            if (evidence['background'] != record or
                    any(evidence['units'].get(key) != unit for key, unit in units.items())):
                raise RuntimeError('Recovery evidence changed; records preserved')
        else:
            atomic_json(evidence_path, {'reason': 'verified-supervisor-job-empty', 'at': utc(),
                                      'bootTime': psutil.boot_time(), 'background': record,
                                      'admission': state, 'units': units})
        if state['instanceId'] == instance:
            state['phase'] = 'quiescing'
        if state.get('pendingInstance') == instance:
            state.pop('pendingInstance')
            state.setdefault('drainingInstances', []).append(instance)
        atomic_json(control.state, state)
        for name in units:
            (control.units / name).unlink()
        if state['instanceId'] == instance:
            state['phase'] = 'stopped'
        atomic_json(control.state, state)
        receipt = {'drained': True, 'sha': record['sha'], 'instanceId': instance,
                   'recovered': True, 'reason': 'verified-supervisor-job-empty', 'at': utc(),
                   'recoveryEvidence': str(evidence_path)}
        atomic_json(Path(record['stoppedFile']), receipt)
    return {**record, 'phase': 'stopped', 'stoppedAt': receipt['at'], 'recoveryEvidence': str(evidence_path)}


def _older_than_boot(identity, boot):
    if not isinstance(identity, dict):
        raise RuntimeError('Incomplete worker identity; automatic recovery refused')
    created = identity.get('created')
    pid = identity.get('pid')
    if (type(pid) is not int or pid <= 0 or isinstance(created, bool)
            or not isinstance(created, (int, float)) or not math.isfinite(created)
            or not 0 < created < boot):
        raise RuntimeError('Worker identity is not proven to predate this boot; records preserved')
    # Reboot timestamps alone are insufficient if the clock changed or the
    # recorded evidence is inconsistent. Never dismiss a matching live owner.
    try:
        actual = psutil.Process(pid)
        if abs(actual.create_time() - created) <= .01:
            raise RuntimeError('Recorded worker process still exists; records preserved')
        # A different creation time proves PID reuse. Do not signal that PID.
    except psutil.NoSuchProcess:
        pass
    except psutil.AccessDenied:
        raise RuntimeError('Worker process identity inaccessible; records preserved') from None


def recover_after_reboot(record, control):
    """Return an updated stopped record; caller persists its background journal.

    The admission lock serializes this operation with every worker reservation.
    Evidence is committed before deleting any stale lease, allowing interruption
    after every individual write/unlink without losing the original records.
    This recovers process admission only, never job completion or DB job status.
    """
    if record.get('protocol') != 'worker-drain-v1':
        raise RuntimeError('Legacy supervisor requires reviewed migration')
    boot = psutil.boot_time()
    try:
        started = datetime.fromisoformat(record['startedAt'])
        if started.tzinfo is None or started.timestamp() >= boot:
            raise ValueError('not before boot')
        instance = record['instanceId']
        if not isinstance(instance, str) or not instance or any(c not in '0123456789abcdef' for c in instance):
            raise ValueError('invalid instance')
    except (KeyError, ValueError, TypeError):
        raise RuntimeError('Same-boot or unproven supervisor launch; orphan recovery requires inspection') from None
    if record.get('process'):
        _older_than_boot(record['process'], boot)
    evidence_path = control.root / 'recovery' / (instance + '.json')
    with control.lock():
        state = control.read()
        if state['instanceId'] != instance:
            raise RuntimeError('Worker generation changed; orphan recovery refused')
        if state.get('owner'):
            _older_than_boot(state['owner'], boot)
        units = {}
        for path in control.units.glob('*.json'):
            value = read_json(path)
            if value.get('instanceId') != instance or path.stem != value.get('token'):
                raise RuntimeError('Foreign or malformed worker lease; records preserved')
            _older_than_boot(value.get('owner'), boot)
            for key in ('child', 'claimed'):
                if key in value:
                    _older_than_boot(value[key], boot)
            units[path.name] = value
        if evidence_path.exists():
            evidence = read_json(evidence_path)
            if evidence.get('instanceId') != instance or evidence.get('sha') != record['sha']:
                raise RuntimeError('Recovery evidence identity mismatch')
            if any(evidence['units'].get(name) != value for name, value in units.items()):
                raise RuntimeError('Worker lease changed during recovery; records preserved')
        else:
            evidence = {'schemaVersion': 1, 'instanceId': instance, 'sha': record['sha'],
                        'reason': 'verified-os-reboot', 'bootTime': boot, 'at': utc(),
                        'background': record, 'admission': state, 'units': units}
            atomic_json(evidence_path, evidence)
        # Closing admission precedes cleanup, including for interrupted starts.
        state['phase'] = 'quiescing'
        atomic_json(control.state, state)
        for name in units:
            (control.units / name).unlink()
        state['phase'] = 'stopped'
        atomic_json(control.state, state)
        receipt = {'drained': True, 'sha': record['sha'], 'instanceId': instance,
                   'recovered': True, 'reason': 'verified-os-reboot',
                   'recoveryEvidence': str(evidence_path), 'at': utc()}
        atomic_json(Path(record['stoppedFile']), receipt)
    return {**record, 'phase': 'stopped', 'stoppedAt': receipt['at'],
            'recoveryEvidence': str(evidence_path)}
