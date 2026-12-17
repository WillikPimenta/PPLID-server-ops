"""Durable supervisor rotation. Call with the environment deployment lock held.

Web traffic has already switched successfully before this transaction begins.
An uncertain background operation never switches web traffic back, kills jobs,
or restarts an older worker generation.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import time
import uuid

from .store import atomic_json, read_json, utc
from .supervisor_control import ControlError, RemoteService, _generation, _protect
from .worker_control import controller, verify_stopped, supports_overlap

# These services loop at cooperative cycle boundaries. Unknown/one-shot robots
# require a reviewed resume policy; replaying their invocation can repeat work.
RESUMABLE = frozenset(('production', 'prioridades_nh', 'brflow_presence', 'controle_sla'))
RESUME_CONFIRMATION_SECONDS = 45
RETRYABLE_RESUME_ERRORS = frozenset(('busy', 'timeout_outcome_unknown', 'unavailable_outcome_unknown'))


def summary(value):
    """Only this allowlist may be exposed by an operational status endpoint."""
    return {key: value.get(key) for key in (
        'schemaVersion', 'id', 'phase', 'step', 'fromSha', 'toSha',
        'fromInstanceId', 'targetInstanceId', 'runId', 'updatedAt', 'lastError',
        'robots', 'resumed', 'checkpointVerified', 'awaitingResumeConfirmation')}


def _seal(value):
    return base64.b64encode(_protect(json.dumps(value).encode('utf-8'))).decode('ascii')


def _unseal(value):
    return json.loads(_protect(base64.b64decode(value), decrypt=True))


class WorkerUpdate:
    def __init__(self, manager):
        self.manager, self.config = manager, manager.config
        self.path = self.config.directory / 'worker-update.json'
        self.background = self.config.directory / 'background.json'

    def save(self, value, step=None):
        if step:
            value['step'] = value['phase'] = step
        value['updatedAt'] = utc()
        value['lastError'] = None
        atomic_json(self.path, value)
        from .progress import step
        step(self.config, value.get('runId'), 'supervisor_update', 'success' if value.get('phase') == 'complete' else 'running', value.get('step'))

    def call(self, generation, service, method, *args, command_id=None, **kwargs):
        token = _generation.set(generation)
        try:
            return RemoteService(service, path=self.config.directory / 'supervisor-control.json',
                                 environment=self.config.environment).call(
                                     method, args, kwargs, command_id=command_id)
        finally:
            _generation.reset(token)

    def resume_robot(self, value, generation, mode, config, command, *, wait, deadline=None):
        if mode == 'controle_sla':
            service, method, args = 'sla_bridge', 'start_controle_sla', ()
            kwargs = {'matricula': '', 'senha': '', 'robot_config': config}
        else:
            service, method, args = 'robots', 'start', (mode,)
            kwargs = {'robot_config': config}
        confirmation_deadline = time.monotonic() + RESUME_CONFIRMATION_SECONDS
        if deadline is not None:
            confirmation_deadline = min(deadline, confirmation_deadline)
        try:
            while True:
                try:
                    return self.call(generation, service, method, *args, command_id=command, **kwargs)
                except ControlError as error:
                    if (not wait or error.code not in RETRYABLE_RESUME_ERRORS
                            or time.monotonic() + 1 >= confirmation_deadline):
                        raise
                    # The executor returns its recorded result for the same
                    # command ID and payload, even if the original reply was lost.
                    if not value.get('awaitingResumeConfirmation'):
                        value['awaitingResumeConfirmation'] = True
                        self.save(value)
                    time.sleep(1)
        finally:
            value.pop('awaitingResumeConfirmation', None)

    def checkpoint(self, value, record):
        """Capture admitted services and close admission under the SAME lock."""
        control = controller(record['release'], record['workerControlDir'])
        configs = self.call(record['instanceId'], 'robots', 'robot_configs')
        status = self.call(record['instanceId'], 'robots', 'status')
        with control.lock():
            admission = control.read()
            if admission['instanceId'] != record['instanceId'] or admission['phase'] != 'open':
                raise RuntimeError('Worker admission changed before checkpoint; preserve generation and inspect')
            units = [read_json(path) for path in control.units.glob('*.json')]
            if any(unit.get('instanceId') != record['instanceId'] for unit in units):
                raise RuntimeError('Foreign worker lease prevents an update checkpoint')
            selected = {unit['kind'][6:] for unit in units if unit['kind'].startswith('robot:')}
            if any(unit['kind'] == 'controle-sla-service' for unit in units):
                selected.add('controle_sla')
            unknown = selected - RESUMABLE
            if unknown and not value.get('overlap'):
                raise RuntimeError('No safe automatic resume policy for active robots: ' + ', '.join(sorted(unknown)))
            if unknown:
                # One-shot/unknown work stays pinned until it ends. Only the
                # reviewed continuous services are eligible for transfer.
                value['nonResumable'] = sorted(unknown)
                selected -= unknown
            for mode in selected:
                if not isinstance(configs.get(mode), dict):
                    raise RuntimeError('Active robot configuration is unavailable: ' + mode)
                if mode != 'controle_sla':
                    entry = status.get(mode, {})
                    if not entry.get('running') or entry.get('runtime', {}).get('status') == 'Parada solicitada':
                        raise RuntimeError('Robot state changed or stop was requested; retry after it settles: ' + mode)
            value['robots'] = sorted(selected)
            value['snapshotBlob'] = _seal({mode: configs[mode] for mode in selected})
            value['checkpointVerified'] = False
            value.setdefault('drainStartedAt', utc())
            # Intent reaches disk before closing admission. On restart while
            # admission is still open, take a fresh checkpoint instead of using
            # intent that predates intervening user activity.
            self.save(value, 'quiescing')
            admission['phase'] = 'quiescing'
            atomic_json(control.state, admission)
        self.verify_checkpoint(value, record)

    def verify_checkpoint(self, value, record):
        # The bridge serializes reads and mutations using the same dispatch
        # lock. After quiescing it refuses new mutations, so these successful
        # reads observe any UI stop/config edit accepted before closure. A
        # legacy bridge which already exited cannot supply this proof.
        status = self.call(record['instanceId'], 'robots', 'status')
        configs = self.call(record['instanceId'], 'robots', 'robot_configs')
        selected = []
        for mode in value['robots']:
            entry = status.get(mode, {})
            stopped = (entry.get('runtime', {}).get('status') in ('Parada solicitada', 'Parada manual')
                       or entry.get('execution', {}).get('result') == 'interrompido')
            if not stopped:
                # A continuous robot may have finished its admitted cycle
                # naturally after closure. Absence of a process alone is not
                # evidence of an operator's stop intent.
                if not isinstance(configs.get(mode), dict):
                    raise RuntimeError('Post-drain robot configuration is unavailable: ' + mode)
                selected.append(mode)
        value['robots'] = selected
        value['snapshotBlob'] = _seal({mode: configs[mode] for mode in selected})
        value['checkpointVerified'] = True
        self.save(value, 'quiescing')

    def verify_target(self, value):
        target = read_json(self.background)
        if target['sha'] != value['toSha'] or target['instanceId'] != value['targetInstanceId']:
            raise RuntimeError('New worker generation changed; resume outcome requires diagnosis')
        self.manager.wait_background(target)
        status = self.call(target['instanceId'], 'robots', 'status')
        for mode in value['robots']:
            if mode == 'controle_sla':
                poller = self.call(target['instanceId'], 'sla', 'status')
                running = poller.get('connected') or poller.get('connecting')
            else:
                running = status.get(mode, {}).get('running')
            if not running:
                raise RuntimeError('Resumed robot is not running; outcome requires diagnosis: ' + mode)

    def rotate(self, sha, run_id='', *, once=False, drain_only=False, command_id=None, interrupt=False):
        if not self.background.exists():
            if self.path.exists() and read_json(self.path).get('phase') != 'complete':
                raise RuntimeError('Background journal is missing during an unfinished update; preserve worker admission and inspect')
            return {'phase': 'not-configured'}  # Never introduce first-time jobs.
        record = read_json(self.background)
        value = read_json(self.path) if self.path.exists() else None
        if value and value.get('phase') != 'complete' and command_id and value['id'] != command_id:
            raise RuntimeError('Another worker command is unfinished')
        if value and command_id and value.get('id') == command_id and value.get('drainSeconds', self.config.timeouts['commandSeconds']) != self.config.timeouts['commandSeconds']:
            raise RuntimeError('Worker drain parameters changed for the same command')
        if value and value.get('phase') != 'complete':
            if value.get('schemaVersion') != 1 or value.get('toSha') != sha:
                raise RuntimeError('Another worker update is unfinished; recover it before deploying another release')
        elif record['sha'] == sha and not drain_only:
            if record.get('phase') != 'stopped':
                self.manager.workers_start(sha)  # Validate identity/admission/readiness.
            return summary(value) if value and value.get('toSha') == sha else {'phase': 'unchanged', 'toSha': sha}
        else:
            # An intentionally stopped supervisor remains stopped across deploys.
            if record.get('phase') == 'stopped':
                verify_stopped(record)
                return {'phase': 'disabled', 'fromSha': record['sha'], 'toSha': sha}
            self.manager.contract(self.config.release(sha), sha)
            self.manager.resources()
            value = {'schemaVersion': 1, 'id': command_id or uuid.uuid4().hex, 'phase': 'planned', 'step': 'planned',
                     'fromSha': record['sha'], 'toSha': sha, 'fromInstanceId': record['instanceId'],
                     'targetInstanceId': None, 'runId': run_id, 'robots': [], 'resumed': []}
            value['mode'] = 'sequential'
            value['fromRecord'] = record
            if command_id:
                value['drainSeconds'] = self.config.timeouts['commandSeconds']
            self.save(value)
        if interrupt and not value.get('interruptAuthorizedAt'):
            value['interruptAuthorizedAt'] = utc()
            value['interruptAuthorizedBy'] = __import__('getpass').getuser()
            self.save(value)
        try:
            if value.get('operatorCancelled'):
                raise RuntimeError('Operator cancelled worker work; automatic resume is forbidden')
            step = value['step']
            if value.get('overlap'):
                return self.rotate_overlap(value, once=once)
            if step not in ('planned', 'quiescing') and value.get('checkpointVerified') is not True:
                raise RuntimeError('Post-closure robot intent was not verified; automatic resume refused')
            if step in ('planned', 'quiescing'):
                if record['instanceId'] != value['fromInstanceId']:
                    raise RuntimeError('Worker generation changed before drain completion')
                control = controller(record['release'], record['workerControlDir'])
                admission = control.status()
                if admission['phase'] == 'open':
                    self.checkpoint(value, record)
                elif not value.get('snapshotBlob'):
                    raise RuntimeError('No durable robot checkpoint exists; automatic resume refused')
                if value.get('checkpointVerified') is not True:
                    self.verify_checkpoint(value, record)
                if once:
                    stopped = self.manager.workers_stop(wait=False)
                    if stopped.get('phase') != 'stopped':
                        self.save(value, 'quiescing')
                        return summary(value)
                else:
                    try:
                        self.manager.workers_stop()
                    except RuntimeError:
                        if not value.get('interruptAuthorizedAt'):
                            raise
                        from .worker_interrupt import interrupt_generation
                        interrupt_generation(self.manager, value)
                        self.manager.workers_stop()
                if value.get('interruptAuthorizedAt'):
                    from .worker_interrupt import reconcile_interrupted
                    reconcile_interrupted(self.manager, value)
                self.save(value, 'stopped')
                step = 'stopped'
            if drain_only:
                return summary(value)
            if step in ('stopped', 'starting'):
                # Persist before launch. workers_start reconciles a lost PID
                # write and reuses a matching live generation without re-launch.
                self.save(value, 'starting')
                target = self.manager.workers_start(sha, update_id=value['id'])
                value['targetInstanceId'] = target['instanceId']
                self.save(value, 'resuming')
                step = 'resuming'
            if step == 'resuming':
                target = read_json(self.background)
                if target['sha'] != sha or target['instanceId'] != value['targetInstanceId']:
                    raise RuntimeError('New worker generation changed; resume outcome requires diagnosis')
                self.manager.wait_background(target)
                configs = _unseal(value['snapshotBlob'])
                current = self.call(target['instanceId'], 'robots', 'robot_configs')
                if any(current.get(mode) != config for mode, config in configs.items()):
                    raise RuntimeError('Robot configuration changed during update; review resume intent without overwriting settings')
                for mode in value['robots']:
                    if mode in value['resumed']:
                        continue
                    attempt = value.get('resumeAttempts', {}).get(mode, 0)
                    command = value['id'] + ':resume:' + mode + ':' + str(attempt)
                    value['pendingCommand'] = command
                    self.save(value, 'resuming')
                    result = self.resume_robot(value, target['instanceId'], mode, configs[mode], command, wait=not once)
                    if not isinstance(result, (list, tuple)) or not result or result[0] is not True:
                        # Do not copy executor error payloads into public state;
                        # they may contain configuration or credential details.
                        # A definite refusal can be retried after an operator
                        # corrects credentials; unknown RPC outcomes retain the
                        # same ID and rely on the generation's replay ledger.
                        value.setdefault('resumeAttempts', {})[mode] = attempt + 1
                        value.pop('pendingCommand', None)
                        raise RuntimeError('Robot could not resume safely; check credentials and executor logs: ' + mode)
                    value['resumed'].append(mode)
                    value.pop('pendingCommand', None)
                    self.save(value)
                self.verify_target(value)
                self.save(value, 'complete')
            elif step == 'complete':
                # The completion write itself may have succeeded immediately
                # before the orchestrator lost its response.
                self.verify_target(value)
                self.save(value, 'complete')
            return summary(value)
        except Exception as error:
            value['phase'] = 'blocked'
            value['lastError'] = str(error)
            value['updatedAt'] = utc()
            atomic_json(self.path, value)
            from .progress import step as record_step
            record_step(self.config, value.get('runId'), 'supervisor_update', 'error', value['lastError'])
            raise RuntimeError('Portal remains available; background update blocked: ' + str(error)) from error

    def drained_source(self, target, run_id):
        value = read_json(self.path) if self.path.exists() else {}
        if not value or value.get('phase') == 'complete':
            return None  # No worker generation was drained by this attempt.
        if (value.get('toSha') != target or value.get('runId') != run_id or value.get('mode') != 'sequential'
                or value.get('phase') != 'stopped' or value.get('step') != 'stopped'
                or not value.get('checkpointVerified') or value.get('targetInstanceId') or value.get('operatorCancelled')):
            raise RuntimeError('Worker checkpoint cannot be reused to restore the previous release')
        return value['fromSha']

    def retarget_drained(self, failed_target, previous, run_id):
        value = read_json(self.path)
        if (value.get('runId') == run_id and value.get('restoredFromTarget') == failed_target
                and value.get('toSha') == previous):
            return  # A retry uses the same checkpoint and command identity.
        if self.drained_source(failed_target, run_id) != previous:
            raise RuntimeError('Previous worker release changed after the migration failed')
        value.update(toSha=previous, restoredFromTarget=failed_target)
        self.save(value)

    def advance_once(self, sha, run_id=''):
        return self.rotate(sha, run_id, once=True)

    def rotate_overlap(self, value, *, once=False):
        """Fence old admission, publish a ready successor, transfer released services.

        The old generation retains every running unit. New queue claims use the
        existing shared lane locks; unique service leases span both generations.
        Repeating this transaction reuses launch intent and RPC command IDs.
        """
        old = value['fromRecord']
        control = controller(old['release'], old['workerControlDir'])
        if value['step'] in ('planned', 'quiescing'):
            if control.status()['phase'] == 'open':
                self.checkpoint(value, old)
            elif not value.get('snapshotBlob'):
                raise RuntimeError('No durable checkpoint; preserve generations')
            if not value.get('checkpointVerified'):
                self.verify_checkpoint(value, old)
            self.save(value, 'overlap-starting')
        if value['step'] == 'overlap-starting':
            target = self.manager.workers_start(value['toSha'], update_id=value['id'], predecessor=old)
            self.manager.wait_background(target)
            value['targetInstanceId'] = target['instanceId']
            value['targetRecord'] = target
            # Persist identity before publication. Recovery can repeat publication.
            self.save(value, 'overlap-transferring')
        target = value['targetRecord']
        self.manager.wait_background(target)
        atomic_json(self.background, target)
        if once:
            value['phase'] = 'draining'
            self.save(value)
        configs = _unseal(value['snapshotBlob'])
        current = self.call(target['instanceId'], 'robots', 'robot_configs')
        if any(current.get(mode) != config for mode, config in configs.items()):
            raise RuntimeError('Robot configuration changed; preserve resume intent')
        deadline = time.monotonic() + self.config.timeouts['commandSeconds']
        while True:
            control.recover_finished(old['instanceId'])
            units = [u for u in control.status()['units'] if u['instanceId'] == old['instanceId']]
            for mode in value['robots']:
                if mode in value['resumed']:
                    continue
                if any(u['kind'] == 'robot:' + mode or
                       (mode == 'controle_sla' and ('controle-sla' in u['kind'] or 'controle_sla' in u['kind']))
                       for u in units):
                    continue
                command = value['id'] + ':transfer:' + mode
                value['pendingCommand'] = command
                self.save(value)
                result = self.resume_robot(value, target['instanceId'], mode, configs[mode], command,
                                           wait=not once, deadline=deadline)
                if not isinstance(result, (list, tuple)) or not result or result[0] is not True:
                    raise RuntimeError('Service transfer refused; inspect executor: ' + mode)
                value['resumed'].append(mode)
                value.pop('pendingCommand', None)
                self.save(value)
            if not units and len(value['resumed']) == len(value['robots']):
                stopped = (self.manager.workers_stop(record=old, wait=False) if once
                           else self.manager.workers_stop(record=old))
                if once and stopped.get('phase') != 'stopped':
                    return summary(value)
                self.verify_target(value)
                self.save(value, 'complete')
                return summary(value)
            if once:
                return summary(value)
            if time.monotonic() >= deadline:
                raise RuntimeError('Successor accepting new work; predecessor still draining; repeat recovery')
            time.sleep(.1)
