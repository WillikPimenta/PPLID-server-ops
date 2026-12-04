"""One forward-only recovery pass for an already approved worker transaction."""
import hashlib
import errno
import json
from pathlib import Path
import time

from .store import atomic_json, read_json
from .worker_diagnostics import diagnose
from .worker_update import WorkerUpdate

ALLOWED_ENVIRONMENTS = ('DEV', 'HOM')


def progress_signature(directory):
    path = Path(directory) / 'worker-update.json'
    value = read_json(path) if path.exists() else {}
    units = []
    for path in (Path(directory) / 'worker-control/units').glob('*.json'):
        try:
            unit = read_json(path)
        except FileNotFoundError:
            continue  # A live watcher may just have released this lease.
        if unit.get('instanceId') == value.get('fromInstanceId'):
            units.append(path.stem)
    units.sort()
    payload = [value.get(k) for k in ('id', 'step', 'targetInstanceId', 'resumed')]
    return hashlib.sha256(json.dumps([payload, units], sort_keys=True).encode()).hexdigest()


def validate_intent(manager, value):
    config = manager.config
    if value.get('operatorCancelled'):
        raise ValueError('operator_cancelled')
    if value.get('schemaVersion') != 1 or not (value.get('overlap') or value.get('mode') == 'sequential'):
        raise ValueError('legacy_transaction')
    if not value.get('id') or not value.get('toSha'):
        raise ValueError('invalid_journal')
    if value.get('step') not in ('planned', 'quiescing', 'stopped', 'starting', 'resuming', 'overlap-starting', 'overlap-transferring'):
        raise ValueError('invalid_journal')
    if value.get('phase') not in ('planned', 'quiescing', 'stopped', 'starting', 'resuming', 'overlap-starting', 'overlap-transferring', 'draining', 'blocked'):
        raise ValueError('invalid_journal')
    if value['step'] == 'overlap-transferring' and not (value.get('targetRecord') and value.get('targetInstanceId')):
        raise ValueError('invalid_journal')
    web = manager.read()
    if web.get('slots', {}).get(web.get('active'), {}).get('sha') != value['toSha']:
        raise ValueError('web_version_changed')
    for key, expected in (('fromRecord', value.get('fromInstanceId')),
                          ('targetRecord', value.get('targetInstanceId'))):
        record = value.get(key)
        if not record and key == 'targetRecord':
            continue
        if (not isinstance(record, dict) or record.get('environment') != config.environment
                or record.get('instanceId') != expected
                or record.get('sha') != value.get('fromSha' if key == 'fromRecord' else 'toSha')
                or Path(record['release']).resolve() != config.release(record['sha']).resolve()
                or Path(record['workerControlDir']).resolve() != (config.directory / 'worker-control').resolve()):
            raise ValueError('invalid_journal')
        for field in ('stopFile', 'readyFile', 'stoppedFile', 'journalPath', 'accountingFile', 'guardianStatusFile'):
            if not record.get(field):
                continue
            resolved = Path(record[field]).resolve()
            shared_journal = field == 'journalPath' and resolved in (
                (config.directory / 'background.json').resolve(),
                (config.directory / 'background-candidate.json').resolve())
            if not shared_journal and not resolved.is_relative_to((config.directory / 'background').resolve()):
                raise ValueError('invalid_journal')
    if not value.get('fromRecord'):
        raise ValueError('invalid_journal')


def reconcile_once(manager, *, now=None):
    """Caller holds environment_lock. No web recovery and no transaction creation."""
    if manager.config.environment not in ALLOWED_ENVIRONMENTS:
        raise ValueError('Worker reconciliation is restricted to DEV/HOM')
    now = time.time() if now is None else now
    directory = manager.config.directory
    path = directory / 'worker-update.json'
    status_path = directory / 'worker-recovery-status.json'
    try:
        previous = read_json(status_path) if status_path.exists() else {}
        if not isinstance(previous, dict):
            raise ValueError('Malformed recovery journal')
    except (OSError, ValueError):
        return {'outcome': 'needs_operator', 'reason': 'invalid_journal'}
    state = {k: previous[k] for k in ('lastProgressAt', 'observed', 'progressSignature') if k in previous}
    state.update(schemaVersion=1, lastAttemptAt=now, outcome='unchanged', reason=None)
    revision = None
    try:
        before_signature = progress_signature(directory)
    except (OSError, ValueError, TypeError, AttributeError):
        before_signature = None
    try:
        value = read_json(path) if path.exists() else {}
        revision = value.get('updatedAt')
        if value and value.get('phase') != 'complete':
            validate_intent(manager, value)
            background = read_json(directory / 'background.json')
            if background.get('phase') == 'stopped' and value.get('step') not in ('stopped', 'starting'):
                raise ValueError('supervisor_intentionally_stopped')
            if (previous.get('outcome') == 'needs_operator'
                    and previous.get('operatorBlockAtRevision') == revision):
                state.update(outcome='needs_operator', reason=previous.get('reason'))
            else:
                WorkerUpdate(manager).advance_once(value['toSha'], value.get('runId', ''))
                state['outcome'] = 'complete' if read_json(path).get('phase') == 'complete' else 'pending'
        elif value:
            state['outcome'] = 'complete'
    except Exception as error:
        cause = error
        codes = []
        storage_retry = False
        while cause:
            codes.append(getattr(cause, 'code', None))
            storage_retry |= (isinstance(cause, OSError) and not isinstance(cause, PermissionError)
                              and cause.errno in (errno.EINTR, errno.EIO, errno.ENOSPC, errno.EBUSY, errno.ETIMEDOUT))
            cause = cause.__cause__
        # Unknown RPC results retain their exact command IDs. Permanent refusals,
        # missing process proof and dead ready targets require operator review.
        transient = any(code in ('busy', 'timeout_outcome_unknown', 'unavailable_outcome_unknown') for code in codes)
        try:
            current = read_json(path) if path.exists() else {}
            if not isinstance(current, dict):
                current = {}
        except (OSError, ValueError):
            current = {}
        starting = current.get('step') in ('starting', 'overlap-starting')
        startup_retry = starting and any(s in str(error) for s in (
            'schema preflight failed', 'supervisor exited', 'readiness timed out'))
        state['outcome'] = 'pending' if transient or startup_retry or storage_retry else 'needs_operator'
        state['reason'] = ('transient_storage' if storage_retry else 'transient_executor' if transient else 'startup_failed' if startup_retry
                           else str(error) if isinstance(error, ValueError) and str(error) in (
                               'legacy_transaction', 'web_version_changed', 'invalid_journal',
                               'supervisor_intentionally_stopped', 'operator_cancelled') else 'unconfirmed_worker_state')
        revision = current.get('updatedAt')
    if state['outcome'] == 'needs_operator':
        state['operatorBlockAtRevision'] = revision
    try:
        signature = progress_signature(directory)
        if ((previous.get('progressSignature') is not None and previous['progressSignature'] != signature)
                or (before_signature is not None and before_signature != signature)):
            state['lastProgressAt'] = now
        state['progressSignature'] = signature
    except (OSError, ValueError, TypeError, AttributeError):
        state.update(outcome='needs_operator', reason='invalid_journal')
    # Observation baselines are durable, but merely reading diagnostics never writes.
    snapshot = diagnose(directory, now=now)
    state['observed'] = snapshot['observed']
    atomic_json(status_path, state)
    web_path = getattr(manager.config, 'state_path', None)
    if web_path and web_path.exists() and state['outcome'] in ('pending', 'complete'):
        from .worker_update import summary
        web = manager.read()
        updated = read_json(path)
        public = summary(updated)
        if web.get('workerUpdate') != public or 'backgroundUpdateError' in web:
            web['workerUpdate'] = public
            web.pop('backgroundUpdateError', None)
            # Only worker summary fields change. No proxy/slot/traffic recovery.
            atomic_json(web_path, web)
    return {key: state.get(key) for key in ('outcome', 'reason', 'lastAttemptAt', 'lastProgressAt')}
