"""Read-only worker evidence inspection. Never admits, replays or deletes work."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import math
import time

import psutil

from .store import read_json

MESSAGES = {
    'work_running': 'Trabalho ainda em execucao; aguardar conclusao.',
    'work_registered': 'Execucao registrada com processo dono vivo; conclusao ainda nao confirmada.',
    'cleanup_pending': 'Limpeza de processos ou registros pendente.',
    'missing_descendant_proof': 'Falta prova de encerramento dos descendentes.',
    'process_identity_unknown': 'Identidade do processo indisponivel; preservar registro.',
    'guardian_missing': 'Acompanhamento encerrado sem recibo de conclusao.',
    'guardian_stale': 'Heartbeat do acompanhamento desatualizado.',
    'guardian_unknown': 'Identidade ou contabilidade do acompanhamento indisponivel.',
    'invalid_journal': 'Journal invalido; inspecao do operador necessaria.',
    'needs_operator': 'Recuperacao exige inspecao do operador.',
    'recovery_storage_error': 'Gravacao de recuperacao indisponivel; intencao preservada.',
    'startup_failed': 'Inicializacao da candidata falhou antes de readiness; nova tentativa pendente.',
    'executor_unavailable': 'Comando ao executor sem resultado confirmado; mesmo ID sera reutilizado.',
    'recovery_unavailable': 'Execucao da recuperacao indisponivel; verificar o console.',
    'recovery_deferred_lock': 'Recuperacao adiada: lock de implantacao ocupado.',
    'operator_cancelled': 'Trabalhos cancelados pelo operador; retomada automatica pausada.',
}


def timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value) and value >= 0:
            return float(value)
        raise ValueError('Invalid timestamp')
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('Missing timezone')
        return parsed.timestamp()
    raise ValueError('Missing timestamp')


def identity_state(identity):
    if not isinstance(identity, dict) or type(identity.get('pid')) is not int:
        return {'state': 'unknown'}
    pid, created = identity['pid'], identity.get('created')
    if (pid <= 0 or not isinstance(created, (int, float)) or isinstance(created, bool)
            or not math.isfinite(created) or created <= 0):
        return {'state': 'unknown'}
    result = {'pid': pid, 'created': created}
    try:
        actual = psutil.Process(pid).create_time()
        result['state'] = 'alive' if actual == created else 'reused'
    except psutil.NoSuchProcess:
        result['state'] = 'exited'
    except (psutil.Error, OSError, ValueError):
        result['state'] = 'unknown'
    return result


def guardian_status(record, now):
    root = record.get('process') or {}
    if record.get('accountingFile'):
        try:
            receipt = read_json(Path(record['accountingFile']))
            if (receipt.get('complete') is True and receipt.get('jobName') == record.get('jobName')
                    and receipt.get('root') == {k: root.get(k) for k in ('pid', 'created')}):
                return {'state': 'complete' if identity_state(root)['state'] in ('exited', 'reused') else 'unknown'}
        except (OSError, ValueError, TypeError):
            pass
    identity = record.get('guardian')
    state = identity_state(identity)
    if state['state'] in ('exited', 'reused'):
        return {**state, 'state': 'dead'}
    if state['state'] != 'alive':
        return state
    try:
        status = read_json(Path(record['guardianStatusFile']))
        heartbeat = timestamp(status['heartbeatAt'])
        if (status.get('guardian') != identity or status.get('jobName') != record.get('jobName')
                or status.get('root') != {k: root.get(k) for k in ('pid', 'created')}
                or heartbeat > now + 5):
            raise ValueError('Unconfirmed witness')
        return {**state, 'state': 'alive' if now - heartbeat <= 15 else 'stale',
                'heartbeatAt': heartbeat, 'activeProcesses': status.get('activeProcesses')}
    except (OSError, ValueError, KeyError, TypeError):
        try:
            starting = now - timestamp(record.get('startedAt')) <= 15
        except ValueError:
            starting = False
        return {**state, 'state': 'starting' if starting else 'unknown'}


def diagnose(directory, *, now=None):
    """Read-only snapshot; observed is a private baseline map, not API output."""
    now = time.time() if now is None else now
    directory = Path(directory)
    result = {'schemaVersion': 1, 'sampledAt': now, 'blockers': [], 'guardians': [],
              'servicesPending': [], 'servicesTransferred': [], 'observed': {}}
    def read_optional(path):
        return read_json(path) if path.exists() else {}
    def blocker(code, key, **fields):
        result['blockers'].append({'code': code, 'key': key, 'message': MESSAGES[code], **fields})
    try:
        recovery = read_optional(directory / 'worker-recovery-status.json')
        monitor = read_optional(directory / 'worker-recovery-monitor.json')
        observed = {**recovery.get('observed', {}), **monitor.get('observed', {})}
        value = read_optional(directory / 'worker-update.json')
        current = read_optional(directory / 'background.json')
        admission = read_optional(directory / 'worker-control/state.json')
        for entry in (recovery, monitor, value, current, admission):
            if not isinstance(entry, dict):
                raise ValueError('Malformed journal')
        pending = bool(value and value.get('phase') != 'complete')
        result.update(phase=value.get('phase', 'unchanged'), step=value.get('step'),
                      fromInstanceId=value.get('fromInstanceId'), targetInstanceId=value.get('targetInstanceId'),
                      admissionInstanceId=admission.get('instanceId'), admissionPhase=admission.get('phase'),
                      servicesPending=[m for m in value.get('robots', []) if m not in value.get('resumed', [])],
                      servicesTransferred=value.get('resumed', []),
                      recovery={k: recovery.get(k) for k in ('outcome', 'lastAttemptAt', 'lastProgressAt',
                                                            'nextAttemptAt', 'reason', 'enabled')})
        result['recovery'].update({k: monitor.get(k) for k in ('enabled', 'sampledAt', 'nextAttemptAt')})
        if (monitor.get('lastAttempt') and
                timestamp(monitor.get('lastAttemptAt', 0)) >= timestamp(recovery.get('lastAttemptAt', 0))):
            result['recovery'].update({k: monitor['lastAttempt'].get(k) for k in (
                'outcome', 'reason', 'lastAttemptAt', 'lastProgressAt')})
            result['recovery']['lastAttemptAt'] = monitor.get('lastAttemptAt')
        from .worker_update import RESUMABLE
        result['servicesPending'] = [m for m in result['servicesPending'] if m in RESUMABLE]
        result['servicesTransferred'] = [m for m in result['servicesTransferred'] if m in RESUMABLE]
        if value.get('operatorCancelled'):
            result['operatorCancelled'] = True
            result['servicesPending'] = []
            result['recovery']['outcome'] = 'paused'
            blocker('operator_cancelled', 'operator:' + str(value.get('id')))
        if pending:
            start_key = 'drain:' + str(value.get('id'))
            since = value.get('drainStartedAt') or observed.get(start_key, now)
            result['observed'][start_key] = since
            result['drainingSince'] = timestamp(since)
            result['drainAgeSeconds'] = max(0, now - timestamp(since))
        records = [current]
        if pending and value.get('fromRecord'):
            records.append(value['fromRecord'])
        seen = set()
        for record in records:
            instance = record.get('instanceId')
            if not instance or instance in seen or record.get('phase') == 'stopped':
                continue
            seen.add(instance)
            for field in ('accountingFile', 'guardianStatusFile'):
                if record.get(field) and not Path(record[field]).resolve().is_relative_to(directory.resolve()):
                    raise ValueError('Foreign accounting path')
            witness = guardian_status(record, now)
            result['guardians'].append({'instanceId': instance, **witness})
            # Legacy launches explicitly lack a witness. Diagnose them during drain only.
            if witness['state'] not in ('alive', 'starting', 'complete') and (pending or record.get('guardian')):
                code = {'dead': 'guardian_missing', 'stale': 'guardian_stale'}.get(witness['state'], 'guardian_unknown')
                blocker(code, 'guardian:' + instance, instanceId=instance)
            if pending and instance == value.get('fromInstanceId') and record.get('drainStatusFile'):
                drain_path = Path(record['drainStatusFile']).resolve()
                if not drain_path.is_relative_to(directory.resolve()):
                    raise ValueError('Foreign drain path')
                drain = read_optional(drain_path)
                if drain and drain.get('instanceId') != instance:
                    raise ValueError('Drain identity changed')
                for child in drain.get('remainingChildren', []):
                    identity = identity_state(child)
                    if identity['state'] in ('exited', 'reused'):
                        continue
                    code = 'cleanup_pending' if identity['state'] == 'alive' else 'process_identity_unknown'
                    blocker(code, 'child:' + str(child.get('pid')), instanceId=instance,
                            kind='descendente', owner=identity)
                if drain.get('remainingChildPids') and 'remainingChildren' not in drain:
                    blocker('missing_descendant_proof', 'legacy-children:' + instance, instanceId=instance,
                            kind='descendentes sem identidade completa')
        if current:
            process = identity_state(current.get('process'))
            ready = False
            if current.get('readyFile'):
                ready_path = Path(current['readyFile']).resolve()
                if not ready_path.is_relative_to(directory.resolve()):
                    raise ValueError('Foreign readiness path')
                receipt = read_optional(ready_path)
                ready = (receipt.get('ready') is True and receipt.get('instanceId') == current.get('instanceId')
                         and receipt.get('sha') == current.get('sha') and process['state'] == 'alive')
            result['current'] = {'instanceId': current.get('instanceId'), 'sha': current.get('sha'),
                                 'ready': ready, 'process': process}
        if pending:
            result['fromSha'], result['toSha'] = value.get('fromSha'), value.get('toSha')
        for path in (directory / 'worker-control/units').glob('*.json'):
            try:
                unit = read_json(path)
            except FileNotFoundError:
                continue
            token = unit['token']
            if (path.stem != token or unit.get('instanceId') not in
                    [admission.get('instanceId'), *admission.get('drainingInstances', [])]):
                raise ValueError('Foreign lease')
            if not pending or unit.get('instanceId') != value.get('fromInstanceId'):
                continue
            owner = identity_state(unit.get('owner'))
            child = identity_state(unit['child']) if unit.get('child') else None
            code = 'work_registered' if owner['state'] == 'alive' else 'missing_descendant_proof'
            if code == 'work_registered' and unit.get('kind') == 'controle-sla-service':
                code = 'cleanup_pending'
            if owner['state'] == 'unknown' or (child and child['state'] == 'unknown'):
                code = 'process_identity_unknown'
            elif child:
                if child['state'] == 'alive':
                    code = 'work_running'
                elif unit.get('accountingReady'):
                    from .worker_protocol import _named_job_active
                    try:
                        code = 'cleanup_pending' if _named_job_active(unit.get('jobName')) == 0 else 'missing_descendant_proof'
                    except (OSError, ValueError, TypeError, AttributeError):
                        code = 'process_identity_unknown'
            key = 'unit:' + token
            since = unit.get('admittedAt') or observed.get(key, now)
            result['observed'][key] = since
            public_id = hashlib.sha256(token.encode()).hexdigest()[:16]
            blocker(code, 'unit:' + public_id, recordId=public_id, instanceId=unit.get('instanceId'),
                    kind=str(unit.get('kind', 'unknown')).replace('\\', '/').rsplit('/', 1)[-1][:128],
                    owner=owner, child=child, since=timestamp(since),
                    ageSeconds=max(0, now - timestamp(since)),
                    ageBasis='admitted' if unit.get('admittedAt') else 'observed')
        if recovery.get('outcome') == 'needs_operator' and pending and not value.get('operatorCancelled'):
            blocker('needs_operator', 'recovery:' + str(value.get('id')))
        if recovery.get('reason') == 'transient_storage' and pending:
            blocker('recovery_storage_error', 'storage:' + str(value.get('id')))
        reason = result.get('recovery', {}).get('reason')
        extra = {'startup_failed': 'startup_failed', 'transient_executor': 'executor_unavailable',
                 'lock_busy': 'recovery_deferred_lock', 'reconcile_unavailable': 'recovery_unavailable'}.get(reason)
        if extra and pending:
            blocker(extra, 'attempt:' + str(value.get('id')))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        blocker('invalid_journal', 'journals')
    return result


def public_snapshot(directory, *, now=None):
    result = diagnose(directory, now=now)
    result.pop('observed', None)
    return result
