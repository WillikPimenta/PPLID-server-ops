"""Explicit operator actions, pinned to existing releases; never deploy web code."""
from pathlib import Path
import re
import subprocess
import sys

import psutil

from . import processes
from .store import atomic_json, read_json, utc
from .worker_control import controller

OPERATIONS = ('start', 'restart', 'cancel-all')


def cancel_native(config, environment, manifest):
    """Cooperative native-robot stop files, scoped to one environment and run."""
    import server_automations as native
    if manifest.exists():
        value = read_json(manifest)
    else:
        value = {'runs': []}
        for mode in native.PILOT_MODES:
            path = native._state_path(config, mode, environment)
            if not path.exists():
                continue
            state = read_json(path)
            if state.get('running') or state.get('status') in ('starting', 'running', 'stopping'):
                value['runs'].append({'mode': mode, 'pid': state.get('supervisorPid'),
                                      'startedAt': state.get('startedAt'), 'requested': False})
        atomic_json(manifest, value)
    counts = {'nativeStopsRequested': 0, 'nativePending': 0, 'nativeBlocked': 0}
    for run in value['runs']:
        path = native._state_path(config, run['mode'], environment)
        state = read_json(path) if path.exists() else {}
        if (not run.get('startedAt') or not run.get('pid') or
                state.get('startedAt') != run['startedAt'] or state.get('supervisorPid') != run['pid'] or
                state.get('targetEnvironment') != environment):
            counts['nativeBlocked'] += 1
            continue
        active = state.get('running') or state.get('status') in ('starting', 'running', 'stopping')
        if active and not run['requested']:
            stop = native._stop_path(config, run['mode'], environment)
            stop.parent.mkdir(parents=True, exist_ok=True)
            stop.touch()
            run['requested'] = True
            atomic_json(manifest, value)
        counts['nativeStopsRequested'] += int(run['requested'])
        counts['nativePending'] += int(bool(active))
    return counts


def native_adapter(config):
    console = str(Path(__file__).resolve().parents[2] / 'ops-console')
    if console not in sys.path:
        sys.path.insert(0, console)
    machine = read_json(config.machine_path)
    settings = read_json(Path(machine.get('envConfigPath', config.base / 'ops/config/env.config.json')))
    settings.setdefault('logDir', str(config.base / 'logs'))
    return lambda manifest: cancel_native(settings, config.environment, manifest)


def queue_adapter(config):
    def run(record, manifest):
        directory = manifest.parent / (manifest.stem + '-runtime')
        directory.mkdir(parents=True, exist_ok=True)
        result = directory / 'result.json'
        spec = directory / 'spec.json'
        atomic_json(spec, {'release': record['release'], 'control': record['workerControlDir'],
                          'environment': config.environment, 'environmentRoot': str(config.root),
                          'manifest': str(manifest), 'result': str(result)})
        result.unlink(missing_ok=True)
        python = str(Path(record['release']) / 'backend/.venv/Scripts/python.exe')
        with (directory / 'action.log').open('ab') as output:
            subprocess.run([python, str(Path(__file__).with_name('cancel_queue.py')), '--spec', str(spec)],
                           stdout=output, stderr=subprocess.STDOUT, timeout=120,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return read_json(result) if result.exists() else {'biBlocked': 1}
    return run


def public(value):
    return {k: value.get(k) for k in ('id', 'operation', 'environment', 'phase', 'sha',
                                     'createdAt', 'updatedAt', 'message', 'counts')}


def valid_record(config, record):
    if (not isinstance(record, dict) or record.get('environment') != config.environment or
            Path(record['release']).resolve() != config.release(record['sha']).resolve() or
            Path(record['workerControlDir']).resolve() != (config.directory / 'worker-control').resolve()):
        return False
    return all(not record.get(field) or Path(record[field]).resolve().is_relative_to(config.directory.resolve())
               for field in ('stopFile', 'stoppedFile', 'readyFile', 'journalPath'))


def cancel_tree(identity):
    """Signal only saved PID+creation identities. Unknown descendants remain blockers."""
    root = psutil.Process(identity['pid'])
    if root.create_time() != identity['created']:
        raise RuntimeError('PID reutilizado; processo preservado')
    targets = [{'pid': child.pid, 'created': child.create_time()} for child in root.children(recursive=True)]
    targets.append(identity)
    for saved in reversed(targets):
        try:
            process = psutil.Process(saved['pid'])
            if process.create_time() != saved['created']:
                raise RuntimeError('Identidade mudou durante cancelamento')
            process.terminate()
        except psutil.NoSuchProcess:
            continue


def advance(manager, operation, command_id, *, expected_instance=None, queue_cancel=None, native_cancel=None, requested_at=None):
    """Caller owns the deployment mutex. Reusing an ID never captures later work."""
    if operation not in OPERATIONS or not re.fullmatch('[0-9a-f]{32}', command_id):
        raise ValueError('Acao ou identificador invalido')
    config = manager.config
    path = config.directory / 'supervisor-actions' / (command_id + '.json')
    if path.exists():
        value = read_json(path)
        if value.get('operation') != operation or value.get('environment') != config.environment:
            raise ValueError('Identificador ja utilizado para outra acao')
        if value['phase'] in ('complete', 'partial', 'blocked'):
            return public(value)
    else:
        record_path = config.directory / 'background.json'
        record = read_json(record_path) if record_path.exists() else None
        if (record or {}).get('instanceId') != expected_instance:
            raise RuntimeError('Supervisor mudou; atualize a tela antes de tentar novamente')
        sha = record['sha'] if record else manager.read()['slots'][manager.read()['active']]['sha']
        config.release(sha)  # Only a valid immutable release identifier is accepted.
        value = {'id': command_id, 'operation': operation, 'environment': config.environment,
                 'phase': 'planned', 'sha': sha, 'record': record, 'createdAt': requested_at or utc(), 'counts': {}}
        atomic_json(path, value)
    def save(phase, message):
        value.update(phase=phase, message=message, updatedAt=utc())
        atomic_json(path, value)
        return public(value)
    try:
        pause = config.directory / 'supervisor-actions/operator-cancel.json'
        if operation != 'cancel-all' and pause.exists():
            from .worker_diagnostics import timestamp
            cancellation_marker = read_json(pause)
            if timestamp(cancellation_marker['createdAt']) > timestamp(value['createdAt']):
                return save('blocked', 'Cancelamento posterior invalidou esta solicitacao de inicio/reinicio.')
            cancellation_id = cancellation_marker['id']
            if not re.fullmatch('[0-9a-f]{32}', cancellation_id):
                raise RuntimeError('Invalid cancellation identity')
            cancelled = read_json(path.parent / (cancellation_id + '.json'))
            if (cancelled.get('id') != cancellation_id or cancelled.get('operation') != 'cancel-all'
                    or cancelled.get('environment') != config.environment):
                raise RuntimeError('Cancellation belongs to another scope')
            if cancelled.get('phase') != 'complete':
                return save('blocked', 'Cancelamento anterior ainda tem pendencias. Revise os bloqueios antes de ligar.')
        update_path = config.directory / 'worker-update.json'
        update = read_json(update_path) if update_path.exists() else {}
        if operation != 'cancel-all' and update and update.get('phase') != 'complete':
            if not update.get('operatorCancelled') or not update.get('operatorCancelId'):
                return save('blocked', 'Troca de supervisor pendente; finalize ou revise a recuperacao antes de ligar.')
            cancel_id = update['operatorCancelId']
            if not re.fullmatch('[0-9a-f]{32}', cancel_id):
                raise RuntimeError('Invalid cancellation identity')
            cancellation = read_json(path.parent / (cancel_id + '.json'))
            if (cancellation.get('id') != cancel_id or cancellation.get('operation') != 'cancel-all'
                    or cancellation.get('environment') != config.environment):
                raise RuntimeError('Cancellation belongs to another scope')
            counts = cancellation.get('counts', {})
            if cancellation.get('phase') != 'complete' or any(counts.get(k) for k in (
                    'biBlocked', 'robotsBlocked', 'nativeBlocked', 'nativePending', 'unconfirmedRecords')):
                return save('blocked', 'Cancelamento ainda tem bloqueios. Revise os registros e confirme o cancelamento antes de ligar.')
            records = [r for r in (update.get('fromRecord'), update.get('targetRecord'), value.get('record')) if r]
            if not records or not all(valid_record(config, r) for r in records):
                raise RuntimeError('Unproven generation during manual recovery')
            for old in {r['instanceId']: r for r in records}.values():
                if (manager.workers_stop(record=old, wait=False).get('phase') != 'stopped' or
                        (old.get('process') and processes.owned(old['process']))):
                    return save('draining', 'Aguardando recibos de encerramento de todas as geracoes canceladas.')
            # Explicit fresh operator start only: preserve the cancelled checkpoint,
            # mark it settled, and never replay its captured robot resume intent.
            atomic_json(path.parent / (command_id + '-cancelled-update.json'), update)
            update.update(phase='complete', step='operator-cancelled', updatedAt=utc())
            atomic_json(update_path, update)
        record = value.get('record')
        if record:
            if not valid_record(config, record):
                return save('blocked', 'Registro do supervisor incompativel com o ambiente; preservar evidencias.')
        if operation == 'cancel-all':
            if not record:
                return save('blocked', 'Supervisor nao configurado; cancelamento requer propriedade registrada.')
            control = controller(record['release'], record['workerControlDir'])
            if control.read()['instanceId'] != record['instanceId']:
                return save('blocked', 'Geracao mudou durante o cancelamento; atualize o estado, sem atingir a nova instancia.')
            from .worker_diagnostics import timestamp
            if not pause.exists() or timestamp(read_json(pause)['createdAt']) < timestamp(value['createdAt']):
                atomic_json(pause, {'id': command_id, 'createdAt': value['createdAt']})
            if value['phase'] == 'planned':
                with control.lock():
                    state = control.read()
                    if state['instanceId'] != record['instanceId']:
                        raise RuntimeError('Geracao mudou; preservar registros')
                    units = [read_json(p) for p in control.units.glob('*.json')]
                    if any(u.get('instanceId') not in [state['instanceId'], *state.get('drainingInstances', [])] for u in units):
                        raise RuntimeError('Registro de outra geracao')
                    value['robots'] = [u for u in units if str(u.get('kind', '')).startswith('robot:')]
                    value['processedRobots'] = []
                    # Durable snapshot precedes closing admission and signalling anything.
                    save('cancelling', 'Cancelamento solicitado; novas admissoes serao fechadas.')
                    state['phase'] = 'quiescing'
                    atomic_json(control.state, state)
                if update and update.get('phase') != 'complete':
                    update['operatorCancelled'] = True
                    update['operatorCancelId'] = read_json(pause)['id']
                    atomic_json(update_path, update)
                Path(record['stopFile']).touch()
            # Repeat closure after an interruption between intent and admission writes.
            control.request(record['instanceId'])
            Path(record['stopFile']).touch()
            background_path = config.directory / 'background.json'
            background = read_json(background_path)
            if background.get('instanceId') != record['instanceId']:
                return save('blocked', 'Registro mudou; cancelamento da nova geracao nao foi presumido.')
            if background.get('phase') != 'stopped':
                background['phase'] = 'draining'
                atomic_json(background_path, background)
            if update and update.get('phase') != 'complete' and update.get('operatorCancelId') != read_json(pause)['id']:
                update['operatorCancelled'] = True
                update['operatorCancelId'] = read_json(pause)['id']
                atomic_json(update_path, update)
            counts = value['counts']
            if native_cancel:
                counts.update(native_cancel(path.parent / (command_id + '-native.json')))
            blocked = counts.get('robotsBlocked', 0)
            for unit in value.get('robots', []):
                if unit['token'] in value['processedRobots']:
                    continue
                try:
                    if not unit.get('child'):
                        raise RuntimeError('Identidade de processo ausente')
                    try:
                        cancel_tree(unit['child'])
                    except psutil.NoSuchProcess:
                        pass
                    counts['robotsSignalled'] = counts.get('robotsSignalled', 0) + 1
                except (psutil.Error, OSError, RuntimeError, KeyError):
                    blocked += 1
                value['processedRobots'].append(unit['token'])
                counts['robotsBlocked'] = blocked
                save('cancelling', 'Cancelamento em andamento; registros de execucao preservados.')
            if queue_cancel is None:
                raise RuntimeError('Cancelamento BI indisponivel nesta instalacao')
            if 'queueResult' not in value:
                try:
                    value['queueResult'] = queue_cancel(record, path.parent / (command_id + '-bi.json'))
                except Exception:
                    value['queueResult'] = {'biBlocked': 1}
                save('cancelling', 'Fila BI processada; aguardando confirmacao dos processos.')
            result = value['queueResult']
            counts.update(result)
            try:
                control.recover_finished(record['instanceId'])
                units = control.status()['units']
                counts['executionRecordsRemaining'] = len(units)
                counts['unconfirmedRecords'] = sum(not u['ownerAlive'] for u in units)
                stopped = manager.workers_stop(record=background, wait=False)
                if stopped.get('phase') == 'stopped':
                    atomic_json(background_path, stopped)
                else:
                    counts['executionRecordsRemaining'] = max(1, counts['executionRecordsRemaining'])
            except Exception:
                counts['unconfirmedRecords'] = max(1, counts.get('unconfirmedRecords', 0))
            has_blocked = blocked or result.get('biBlocked') or counts.get('unconfirmedRecords') or counts.get('nativeBlocked')
            if not has_blocked and (counts.get('executionRecordsRemaining') or counts.get('nativePending')):
                return save('cancelling', 'Cancelamento solicitado; aguardando encerramento comprovado dos trabalhos.')
            return save('partial' if has_blocked else 'complete',
                        'Cancelamento processado. Supervisor em drenagem; confira bloqueados e encerramentos pendentes.')
        if value['phase'] == 'planned':
            if record:
                manager.reconcile_background_process(record)
                control = controller(record['release'], record['workerControlDir'])
                status = control.status()
                alive = bool(record.get('process') and processes.owned(record['process']))
                if (operation == 'start' and alive and status['phase'] == 'open'
                        and record.get('phase') != 'draining' and not Path(record['stopFile']).exists()):
                    manager.wait_background(record)
                    return save('complete', 'Supervisor ja esta ligado e pronto; nenhuma instancia criada.')
                # Persist drain intent before stop; a repeated restart never stops its successor.
                save('draining', 'Aguardando encerramento confirmado do supervisor anterior.')
            else:
                save('starting', 'Iniciando supervisor na versao ativa registrada.')
        if value['phase'] == 'draining':
            stopped = manager.workers_stop(record=record, wait=False)
            if (stopped.get('phase') != 'stopped' or
                    (record.get('process') and processes.owned(record['process']))):
                return save('draining', 'Supervisor drenando trabalhos; nenhum processo foi forcado.')
            # A promoted generation may still name background-candidate.json as
            # its journal. Publish the verified receipt to the canonical record
            # before workers_start reads it; never overwrite another generation.
            canonical = config.directory / 'background.json'
            if read_json(canonical).get('instanceId') != record['instanceId']:
                return save('blocked', 'Outra geracao assumiu o supervisor; inicio anterior nao sera repetido.')
            atomic_json(canonical, stopped)
            save('starting', 'Encerramento confirmado; iniciando a mesma versao do supervisor.')
        target = manager.workers_start(value['sha'], update_id='manual-' + command_id)
        value['targetInstanceId'] = target['instanceId']
        return save('complete', 'Supervisor ligado e pronto, sem deploy. Robos parados nao foram reiniciados automaticamente.')
    except Exception as error:
        # No raw paths, application exceptions or credential payloads in API results.
        value['privateError'] = str(error)
        return save('blocked', 'Acao bloqueada: identidade, compatibilidade ou encerramento nao confirmado. Consulte os registros operacionais.')
