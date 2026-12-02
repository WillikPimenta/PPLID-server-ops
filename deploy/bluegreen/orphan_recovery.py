"""Recover admission records only when a reboot proves old processes are gone.

Legacy worker Job Objects are unnamed. Once their owner dies, a dead launcher
PID does not prove that its descendants exited. Same-boot crashes deliberately
remain blocked; neither leases nor database jobs are guessed away.
"""
from datetime import datetime
import math
from pathlib import Path

import psutil

from .store import atomic_json, read_json, utc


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
