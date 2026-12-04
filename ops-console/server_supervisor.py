"""Authenticated manual supervisor actions; background execution, durable status."""
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import server_ops

_lock = threading.Lock()
_running = {}
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from deploy.bluegreen.store import atomic_json, utc


def status(config, environment, command_id):
    if environment not in ('MAIN', 'DEV', 'HOM') or not isinstance(command_id, str) or not re.fullmatch('[0-9a-f]{32}', command_id):
        raise ValueError('Ambiente ou identificador invalido')
    path = server_ops.get_base_dir(config) / 'deploy' / environment / 'bluegreen/supervisor-actions' / (command_id + '.json')
    if not path.exists():
        dispatch = path.with_suffix('.dispatch.json')
        if dispatch.exists():
            path = dispatch
        else:
            return {'id': command_id, 'environment': environment, 'phase': 'queued', 'message': 'Aguardando lock de operacao.'}
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Invalid operation journal')
    return {key: value.get(key) for key in ('id', 'environment', 'operation', 'phase', 'sha', 'message', 'counts', 'updatedAt')}


def request(config, environment, body):
    if not isinstance(body, dict):
        return {'ok': False, 'error': 'Solicitacao invalida.'}
    if environment not in ('MAIN', 'DEV', 'HOM') or body.get('confirmed') is not True:
        return {'ok': False, 'error': 'Confirmacao explicita do ambiente e da acao obrigatoria.'}
    operation = body.get('operation')
    command_id = body.get('commandId', '')
    if operation not in ('start', 'restart', 'cancel-all', 'update') or not isinstance(command_id, str) or not re.fullmatch('[0-9a-f]{32}', command_id):
        return {'ok': False, 'error': 'Acao ou identificador invalido.'}
    if operation == 'update' and (not re.fullmatch('[0-9a-f]{7,40}', body.get('sha', ''))
            or type(body.get('drainTimeout', 600)) is not int or not 1 <= body.get('drainTimeout', 600) <= 3600):
        return {'ok': False, 'error': 'Versao instalada e prazo valido obrigatorios.'}
    disabled = server_ops.require_env_enabled(config, environment)
    if disabled:
        return disabled
    if not server_ops.uses_bluegreen(config, environment):
        return {'ok': False, 'error': 'Controle requer supervisor blue-green registrado.'}
    base = server_ops.get_base_dir(config)
    schema_path = base / 'deploy' / environment / 'bluegreen/schema-deploy.json'
    if schema_path.exists() and json.loads(schema_path.read_text(encoding='utf-8')).get('phase') != 'complete':
        return {'ok': False, 'error': 'Atualizacao do banco em andamento ou pendente; recupere a mesma operacao antes de controlar o supervisor.'}
    if server_ops.is_deploy_busy(base, environment):
        return {'ok': False, 'error': 'Deploy em andamento; aguarde antes de controlar o supervisor.'}
    existing = status(config, environment, command_id)
    if existing.get('operation') and existing['operation'] != operation:
        return {'ok': False, 'error': 'Identificador pertence a outra acao.'}
    if existing['phase'] in ('complete', 'partial', 'blocked') and not (operation == 'update' and existing['phase'] == 'blocked'):
        return {'ok': True, 'action': 'supervisor', **existing}
    with _lock:
        key = (environment, command_id)
        others = [thread for (env, active), thread in _running.items() if env == environment and active != command_id]
        if others and (operation != 'cancel-all' or any(getattr(t, 'supervisor_operation', None) == 'cancel-all' for t in others)):
            return {'ok': False, 'error': 'Outra acao de supervisor esta em andamento neste ambiente.'}
        if key not in _running:
            background = base / 'deploy' / environment / 'bluegreen/background.json'
            record = json.loads(background.read_text(encoding='utf-8-sig')) if background.exists() else {}
            dispatch = base / 'deploy' / environment / 'bluegreen/supervisor-actions' / (command_id + '.dispatch.json')
            intent = json.loads(dispatch.read_text(encoding='utf-8')) if dispatch.exists() else {
                'id': command_id, 'environment': environment, 'operation': operation,
                'phase': 'queued', 'expectedInstance': record.get('instanceId', ''),
                'createdAt': utc(),
                'message': 'Aguardando execucao da acao do supervisor.'}
            if operation == 'update':
                if intent.get('sha', body['sha']) != body['sha'] or intent.get('drainTimeout', body.get('drainTimeout', 600)) != body.get('drainTimeout', 600):
                    return {'ok': False, 'error': 'Identidade pertence a outros parametros.'}
                intent.update(sha=body['sha'], drainTimeout=body.get('drainTimeout', 600),
                              interrupt=intent.get('interrupt', False) or body.get('interruptAfterTimeout') is True,
                              phase='queued')
            atomic_json(dispatch, intent)
            expected = intent['expectedInstance']
            def worker():
                try:
                    if operation == 'update':
                        args = [sys.executable, '-m', 'deploy.bluegreen.cli', 'workers-update',
                                '--machine-config', str(base / 'machine.config.json'), '--environment', environment,
                                '--sha', intent['sha'], '--command-id', command_id, '--drain-timeout', str(intent['drainTimeout'])]
                        if intent['interrupt']:
                            args.append('--interrupt-after-timeout')
                        if expected:
                            args += ['--expected-instance', expected]
                        completed = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                            timeout=intent['drainTimeout'] + 180, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                        payload = json.loads(completed.stdout)
                        phase = payload.get('state', {}).get('phase')
                        intent.update(phase='complete' if completed.returncode == 0 and phase in ('complete', 'unchanged', 'disabled') else 'blocked',
                                      message='Atualizacao concluida.' if completed.returncode == 0 else 'Atualizacao bloqueada; consulte o diario e retome a mesma identidade.', updatedAt=utc())
                        atomic_json(dispatch, intent)
                        return
                    deadline = time.monotonic() + 600
                    while time.monotonic() < deadline:
                        args = [sys.executable, '-m', 'deploy.bluegreen.cli', 'supervisor-action',
                                '--machine-config', str(base / 'machine.config.json'), '--environment', environment,
                                '--operation', operation, '--command-id', command_id]
                        args += ['--requested-at', intent['createdAt']]
                        if expected:
                            args += ['--expected-instance', expected]
                        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                                                timeout=240, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                        payload = json.loads(result.stdout)
                        if result.returncode and payload.get('error') != 'Deploy lock busy':
                            intent.update(phase='blocked', message='Acao nao confirmada. Atualize o estado e consulte os registros antes de repetir.')
                            atomic_json(dispatch, intent)
                            return
                        if payload.get('state', {}).get('phase') in ('complete', 'partial', 'blocked'):
                            return
                        time.sleep(1)
                except Exception as error:
                    intent.update(phase='blocked', message='Executor da acao indisponivel; confira o estado antes de repetir.',
                                  privateError=type(error).__name__)
                    atomic_json(dispatch, intent)
                finally:
                    with _lock:
                        _running.pop(key, None)
            thread = threading.Thread(target=worker, name='supervisor-action-' + environment, daemon=True)
            thread.supervisor_operation = operation
            _running[key] = thread
            try:
                thread.start()
            except Exception:
                _running.pop(key, None)
                intent.update(phase='blocked', message='Nao foi possivel iniciar o executor da acao.')
                atomic_json(dispatch, intent)
                return {'ok': False, 'error': intent['message']}
    return {'ok': True, 'accepted': True, 'action': 'supervisor', 'id': command_id,
            'environment': environment, 'phase': 'queued', 'message': 'Acao do supervisor solicitada; sem deploy.'}
