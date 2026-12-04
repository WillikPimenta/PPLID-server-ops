"""Reconcile dead deploy controllers only. Never start/stop any work."""
import psutil
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server_ops
from deploy.bluegreen.store import atomic_json, environment_lock, read_json, utc


def reconcile(config):
    base = server_ops.get_base_dir(config)
    for environment in ('MAIN', 'DEV', 'HOM'):
        if not server_ops.is_env_enabled(config, environment):
            continue
        root = base / 'deploy' / environment
        path = root / 'deploy-state.json'
        if not path.exists():
            continue
        try:
            with environment_lock(environment, root):
                value = read_json(path)
                if not value.get('attemptRunning') or not value.get('executor'):
                    continue
                saved = value['executor']
                try:
                    if psutil.Process(saved['pid']).create_time() == saved['created']:
                        continue
                except psutil.NoSuchProcess:
                    pass
                # The migration's Job Object and database lock may still be
                # alive. Finalize the LOST CONTROLLER, not the business work.
                value.update(status='failed', attemptRunning=False, attemptResult='controller_lost',
                    finishedAt=utc(), lastError='Controlador encerrado. Trabalhos podem continuar; recupere a mesma operacao.')
                atomic_json(path, value)
        except (OSError, RuntimeError, ValueError, KeyError, psutil.Error):
            continue  # Busy or ambiguous identities remain protected.
