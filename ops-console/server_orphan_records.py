"""Authenticated console adapter. No termination or business cancellation."""
from pathlib import Path
import subprocess
import sys
from contextlib import nullcontext
from tempfile import mkdtemp

import server_ops
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from deploy.bluegreen.store import atomic_json, environment_lock, read_json
from deploy.bluegreen.worker_control import controller


def run(config, environment, operator, body=None):
    if environment not in ('MAIN', 'DEV', 'HOM') or not operator:
        raise ValueError('Ambiente ou operador invalido')
    if server_ops.require_env_enabled(config, environment) or not server_ops.uses_bluegreen(config, environment):
        raise ValueError('Ambiente blue-green indisponivel')
    base = server_ops.get_base_dir(config)
    directory = base / 'deploy' / environment / 'bluegreen'
    with environment_lock(environment, base / 'deploy' / environment):
        schema_path = directory / 'schema-deploy.json'
        if schema_path.exists() and read_json(schema_path).get('phase') != 'complete':
            raise RuntimeError('Schema recovery owns the environment; records preserved')
        state = read_json(directory / 'background.json')
        release = Path(state['release']).resolve()
        # Use the normal Config resolver; never trust a journal-supplied path.
        from deploy.bluegreen.config import Config
        selected = Config.load(base / 'machine.config.json', environment)
        if release != selected.release(state['sha']).resolve() or state.get('environment') != environment:
            raise ValueError('Release divergente do ambiente')
        control = directory / 'worker-control'
        controller(release, control)
        with nullcontext(mkdtemp(prefix='orphan-record-', dir=directory)) as temp:
            runtime = Path(temp)
            spec = runtime / 'spec.json'
            result = runtime / 'result.json'
            atomic_json(spec, {'release': str(release), 'runtime': str(runtime), 'result': str(result),
                              'control': str(control), 'environment': environment,
                              'operator': operator, 'body': body})
            with (runtime / 'action.log').open('ab') as output:
                completed = subprocess.run([str(release / 'backend/.venv/Scripts/python.exe'),
                    str(Path(__file__).resolve().parents[1] / 'deploy/bluegreen/queue_inspection.py'), str(spec)],
                    stdout=output, stderr=subprocess.STDOUT, timeout=30,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if completed.returncode or not result.exists():
                raise RuntimeError('Consulta recusada ou evidencia indisponivel; registros preservados')
            return read_json(result)
