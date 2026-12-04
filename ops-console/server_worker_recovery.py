"""Opt-in worker reconciliation. Dedicated threads never run in HTTP requests."""
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time

import server_ops

OPS_ROOT = Path(__file__).resolve().parents[1]
if str(OPS_ROOT) not in sys.path:
    sys.path.insert(0, str(OPS_ROOT))
from deploy.bluegreen.store import atomic_json, read_json, environment_lock
from deploy.bluegreen.worker_diagnostics import diagnose
from deploy.bluegreen.worker_alerts import alerts_for

_lock = threading.Lock()
_stop = threading.Event()
_threads = []
log = logging.getLogger(__name__)


def settings_for(config, environment):
    env = config.get(environment)
    bluegreen = env.get('blueGreen') if isinstance(env, dict) else None
    supplied = bluegreen.get('workerRecovery') if isinstance(bluegreen, dict) else None
    if not isinstance(supplied, dict):
        supplied = {}
    def number(key, default, low, high):
        value = supplied.get(key, default)
        return value if type(value) in (int, float) and low <= value <= high else default
    return {'enabled': supplied.get('enabled') is True,
            'intervalSeconds': number('intervalSeconds', 30, 5, 3600),
            'warnAfterSeconds': number('warnAfterSeconds', 600, 15, 86400),
            'criticalAfterSeconds': max(number('criticalAfterSeconds', 1800, 15, 86400),
                                        number('warnAfterSeconds', 600, 15, 86400))}


def run_reconcile(config, environment):
    if environment not in ('DEV', 'HOM'):
        raise ValueError('Worker reconciliation is restricted to DEV/HOM')
    base = server_ops.get_base_dir(config)
    machine = base / 'machine.config.json'
    startup = config[environment]['blueGreen'].get('startupSeconds', 90)
    command = [sys.executable, '-m', 'deploy.bluegreen.cli', 'workers-reconcile',
               '--machine-config', str(machine), '--environment', environment]
    try:
        result = subprocess.run(command, cwd=OPS_ROOT, capture_output=True, text=True,
                                timeout=2 * float(startup) + 30,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError('Invalid CLI response')
        if result.returncode or not payload.get('ok'):
            reason = 'lock_busy' if payload.get('error') == 'Deploy lock busy' else 'reconcile_unavailable'
            return {'outcome': 'deferred', 'reason': reason}
        state = payload.get('state')
        if not isinstance(state, dict) or state.get('outcome') not in ('unchanged', 'pending', 'complete', 'needs_operator'):
            raise ValueError('Invalid recovery outcome')
        return {k: state.get(k) for k in ('outcome', 'reason', 'lastAttemptAt', 'lastProgressAt')}
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return {'outcome': 'deferred', 'reason': 'reconcile_unavailable'}


def tick(config, environment, *, now=None):
    # Do not even resolve paths/configuration for MAIN or a disabled environment.
    if environment not in ('DEV', 'HOM') or not server_ops.is_env_enabled(config, environment):
        return
    env = config.get(environment, {})
    if env.get('deployStrategy') != 'blueGreen':
        return
    clock = time.time if now is None else lambda: now
    sampled = clock()
    directory = server_ops.get_base_dir(config) / 'deploy' / environment / 'bluegreen'
    if not directory.exists():
        return
    try:
        with environment_lock('WorkerMonitor-' + environment, directory / 'worker-monitor-lock'):
            return _tick_locked(config, environment, directory, sampled, clock)
    except RuntimeError as error:
        if str(error) != 'Deploy lock busy':
            raise


def _tick_locked(config, environment, directory, now, clock):
    settings = settings_for(config, environment)
    runtime_path = directory / 'worker-recovery-monitor.json'
    try:
        runtime = read_json(runtime_path) if runtime_path.exists() else {}
    except (OSError, ValueError):
        runtime = {}
    attempt = None
    unfinished = False
    if settings['enabled'] and (directory / 'worker-update.json').exists():
        try:
            journal = read_json(directory / 'worker-update.json')
            unfinished = journal.get('phase') != 'complete'
        except (OSError, ValueError, AttributeError):
            unfinished = False
        if unfinished:
            attempt = run_reconcile(config, environment)
    attempt_at = now
    now = clock()
    snapshot = diagnose(directory, now=now)
    # Baselines owned by the monitor do not race with the CLI's recovery journal.
    for key, value in snapshot['observed'].items():
        runtime.setdefault('observed', {}).setdefault(key, value)
    if str(OPS_ROOT / 'lib') not in sys.path:
        sys.path.insert(0, str(OPS_ROOT / 'lib'))
    import ops_store
    base = server_ops.get_base_dir(config)
    db = server_ops.get_ops_store_db_path(base) or base / 'ops/data/ops-store.db'
    ops_store.init_store(db)
    pending = snapshot.get('phase') not in ('complete', 'unchanged')
    generation = (snapshot.get('fromInstanceId') if pending else None) or snapshot.get('admissionInstanceId') or 'unknown'
    baselines = dict(runtime.get('alertFirstSeen', {})) if runtime.get('alertGeneration') == generation else {}
    for key, since in ops_store.worker_alert_baselines(environment, generation, db_path=db).items():
        if since is None:
            baselines.pop(key, None)
        else:
            baselines[key] = since
    alerts, first_seen = alerts_for(snapshot, settings, baselines, now=now)
    events = ops_store.sync_worker_alerts(environment, generation, alerts, db_path=db)
    for event in events:
        log.log(logging.INFO if event['severity'] == 'info' else logging.WARNING,
                '%s %s', environment, event['title'])
    runtime.update(schemaVersion=1, sampledAt=now, enabled=settings['enabled'],
                   nextAttemptAt=now + settings['intervalSeconds'] if settings['enabled'] and unfinished else None,
                   alertFirstSeen=first_seen, alertGeneration=generation)
    if attempt:
        runtime['lastAttempt'] = attempt
        runtime['lastAttemptAt'] = attempt.get('lastAttemptAt') or attempt_at
    # Remove obsolete baselines, preserving first observations of remaining records.
    runtime['observed'] = {key: runtime['observed'][key] for key in snapshot['observed']}
    atomic_json(runtime_path, runtime)


def start(config):
    with _lock:
        if any(t.is_alive() for t in _threads):
            return
        _stop.clear()
        _threads.clear()
        def worker(environment):
            while not _stop.is_set():
                try:
                    tick(config, environment)
                except Exception:
                    # No exception arguments: corrupt files may contain private payloads.
                    log.error('Worker monitoring unavailable for %s', environment)
                _stop.wait(settings_for(config, environment)['intervalSeconds'])
        for environment in ('DEV', 'HOM'):
            thread = threading.Thread(target=worker, args=(environment,),
                                      name='worker-recovery-' + environment, daemon=True)
            _threads.append(thread)
            thread.start()


def stop():
    _stop.set()
    for thread in _threads:
        thread.join(timeout=1)
