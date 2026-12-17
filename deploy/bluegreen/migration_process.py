"""Bounded migration subprocesses; PID/creation and Job Object survive the CLI."""
import os
from pathlib import Path
import secrets
import time

from . import processes
from .store import atomic_json, read_json


def options(config):
    supplied = config.bg.get('migrations', {})
    defaults = {'connectSeconds': 5, 'advisorySeconds': 30, 'lockMilliseconds': 2000,
                'statementMilliseconds': 60000, 'totalSeconds': 900}
    result = {key: supplied.get(key, value) for key, value in defaults.items()}
    if any(type(value) is not int or value <= 0 for value in result.values()) or result['totalSeconds'] > 3600:
        raise ValueError('Invalid migration time limits')
    return result


def run(manager, sha, runtime, *, plan_only=False, rehearsal=None, expected_plan=None, excluded_clusters=()):
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    limits = options(manager.config)
    marker = runtime / ('planner-process.json' if plan_only else 'process.json')
    saved = read_json(marker) if marker.exists() else None
    if saved and saved.get('sha') != sha:
        raise RuntimeError('Migration process identity belongs to another release')
    if saved:
        from .worker_protocol import _named_job_active
        alive = processes.owned(saved.get('process', {}))
        count = _named_job_active(saved['jobName'])
        receipt = Path(saved['accountingFile'])
        complete = read_json(receipt) if receipt.exists() else {}
        root = {key: (saved.get('process') or {}).get(key) for key in ('pid', 'created')}
        proved = (complete.get('jobName') == saved['jobName'] and complete.get('root') == root
                  and complete.get('complete') is True)
        if alive or count not in (0, None) or (count is None and not proved):
            raise RuntimeError('Previous migration process unconfirmed; no duplicate launched')
        if saved.get('phase') == 'complete' and not plan_only:
            return read_json(runtime / ('plan.json' if plan_only else 'migration.json'))
        effect = runtime / 'migration.json'
        if not plan_only and effect.exists():
            outcome = read_json(effect)
            if outcome.get('phase') == 'complete' and outcome.get('sha') == sha:
                saved['phase'] = 'complete'
                atomic_json(marker, saved)
                return outcome
            if saved.get('phase') == 'failed' and outcome.get('phase') == 'unchanged' and outcome.get('sha') == sha:
                raise RuntimeError('Previous migration failed with an unchanged database receipt')
    spec = runtime / ('planner-spec.json' if plan_only else 'spec.json')
    (runtime / 'cancel').unlink(missing_ok=True)
    value = {'sha': sha, 'jobName': 'Local\\PPLID-migrations-' + secrets.token_hex(16),
             'phase': 'launching', 'process': None, 'accountingFile': str(runtime / ('plan-accounting.json' if plan_only else 'accounting.json'))}
    budget = min(60, limits['totalSeconds']) if plan_only else limits['totalSeconds']
    value.update(startedAt=time.time(), deadlineAt=time.time() + budget)
    deadline = time.monotonic() + budget
    atomic_json(marker, value)
    planned = runtime / 'plan.json'
    expected = expected_plan if rehearsal else read_json(planned) if not plan_only and planned.exists() else None
    atomic_json(spec, {'sha': sha, 'release': str(manager.config.release(sha)), 'runtime': str(runtime),
                       'environment': manager.config.environment, 'options': limits, 'planOnly': plan_only,
                       'expectedDatabaseBinding': expected.get('databaseBinding') if expected and not rehearsal else None,
                       'expectedPlan': expected, 'rehearsal': rehearsal, 'excludedClusters': list(excluded_clusters)})

    def bound(identity):
        value['process'] = identity
        value['phase'] = 'running'
        atomic_json(marker, value)
    env = None
    if rehearsal:
        keep = {'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'PATH', 'PATHEXT', 'COMSPEC', 'OS', 'USERPROFILE'}
        if rehearsal.get('passwordEnv'):
            keep.add(rehearsal['passwordEnv'])
        env = {key: value for key, value in os.environ.items() if key.upper() in keep}
        env['PYTHONUTF8'] = '1'
    process = processes.launch([str(manager.config.release(sha) / 'backend/.venv/Scripts/python.exe'),
        str(Path(__file__).with_name('automatic_migrations.py')), str(spec)], runtime / 'migrations.log',
        job_name=value['jobName'], bound=bound, accounting_path=Path(value['accountingFile']), env=env)
    while process.poll() is None and time.monotonic() < deadline:
        time.sleep(.1)
    if process.poll() is None:
        (runtime / 'cancel').touch()
        try:
            process.wait(timeout=15)
        except Exception:
            from .worker_interrupt import terminate_job
            terminate_job(value['jobName'], value['process'])
            process.wait(timeout=15)
        value['phase'] = 'timeout'
        atomic_json(marker, value)
        raise TimeoutError('Migration budget exceeded; inspect migration evidence')
    from .worker_protocol import _named_job_active
    while True:
        count = _named_job_active(value['jobName'])
        proof_path = Path(value['accountingFile'])
        proof = read_json(proof_path) if proof_path.exists() else {}
        if count == 0 or (proof.get('complete') is True and proof.get('jobName') == value['jobName']
                          and proof.get('root') == {key: value['process'][key] for key in ('pid', 'created')}):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('Migration descendants not confirmed stopped')
        time.sleep(.1)
    value['phase'] = 'complete' if process.returncode == 0 else 'failed'
    atomic_json(marker, value)
    if process.returncode:
        raise RuntimeError('Automatic migration failed; inspect migrations.log')
    return read_json(runtime / ('plan.json' if plan_only else 'migration.json'))
