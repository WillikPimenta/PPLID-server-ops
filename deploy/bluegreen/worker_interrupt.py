"""Explicit generation-scoped interruption. Never terminate by PID alone."""
import ctypes
import re

import psutil

from .store import atomic_json, read_json, utc
from .worker_control import controller


def terminate_job(name, identity):
    if not re.fullmatch(r'Local\\PPLID-(worker|migrations|supervisor)-[0-9a-f]{32}', name or ''):
        raise ValueError('Unreviewed process containment')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenJobObjectW.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_wchar_p]
    kernel.OpenJobObjectW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    kernel.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    process = kernel.OpenProcess(0x1000, False, identity['pid'])
    if not process:
        raise RuntimeError('Process identity cannot be held; no termination')
    job = None
    try:
        if psutil.Process(identity['pid']).create_time() != identity['created']:
            raise RuntimeError('Reused PID; process preserved')
        job = kernel.OpenJobObjectW(0x0004 | 0x0008, False, name)
        belongs = ctypes.c_int()
        if not job or not kernel.IsProcessInJob(process, job, ctypes.byref(belongs)) or not belongs.value:
            raise RuntimeError('Process not contained by the recorded generation')
        if not kernel.TerminateJobObject(job, 1):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if job:
            kernel.CloseHandle(job)
        kernel.CloseHandle(process)


def interrupt_generation(manager, value):
    if not value.get('interruptAuthorizedAt'):
        raise RuntimeError('Interruption not authorized')
    record = value['fromRecord']
    control = controller(record['release'], record['workerControlDir'])
    with control.lock():
        state = control.read()
        if state['instanceId'] != value['fromInstanceId'] or state['phase'] != 'quiescing':
            raise RuntimeError('Generation changed before interruption')
        snapshot = [read_json(path) for path in control.units.glob('*.json')]
        if any(unit.get('instanceId') == value['fromInstanceId'] and unit.get('kind') == 'db-sync-job' for unit in snapshot):
            from pathlib import Path
            capability = Path(record['release']) / 'backend/apps/common/bot_db_sync_queue.py'
            if not capability.is_file() or 'def recover_interrupted_attempt(' not in capability.read_text(encoding='utf-8'):
                raise RuntimeError('Old release has no safe interrupted-attempt recovery; cooperative drain required')
        for path in control.units.glob('*.json'):
            unit = read_json(path)
            if unit.get('instanceId') != value['fromInstanceId'] or unit.get('parentToken'):
                continue
            if not unit.get('accountingReady') or not unit.get('child'):
                continue  # Cooperative in-process services are never killed here.
            if unit.get('jobName') != 'Local\\PPLID-worker-' + unit['token']:
                raise RuntimeError('Invalid generation containment')
            try:
                process = psutil.Process(unit['child']['pid'])
                if process.create_time() != unit['child']['created']:
                    raise RuntimeError('Reused executor PID; preserve evidence')
            except psutil.NoSuchProcess:
                continue
            event = control.root / 'recovery/interruptions' / (unit['token'] + '.json')
            event.parent.mkdir(parents=True, exist_ok=True)
            executions = [u for u in snapshot if u.get('parentToken') == unit['token'] and u.get('kind') == 'db-sync-job']
            payload = {'commandId': value['id'], 'at': utc(), 'unit': unit, 'executions': executions, 'phase': 'requested'}
            atomic_json(event, payload)
            terminate_job(unit['jobName'], unit['child'])
            atomic_json(event, {**payload, 'phase': 'signalled'})
        # Threads/services can be stuck inside the supervisor itself (for
        # example a legacy SLA watcher). The explicit authorization covers
        # this OLD generation only, after validating its named containment.
        root = record.get('process')
        if root and not record.get('accountingReady'):
            raise RuntimeError('Old supervisor containment unavailable; supervisor termination refused')
        if root and record.get('accountingReady'):
            if record.get('jobName') != 'Local\\PPLID-supervisor-' + value['fromInstanceId']:
                raise RuntimeError('Supervisor containment differs from the old generation')
            owner = state.get('owner') or {}
            if not owner.get('pid') or not owner.get('created') or record['instanceId'] != value['fromInstanceId']:
                raise RuntimeError('Supervisor owner changed before interruption')
            from pathlib import Path
            event = control.root / 'recovery/interruptions' / (value['fromInstanceId'] + '.json')
            event.parent.mkdir(parents=True, exist_ok=True)
            payload = {'commandId': value['id'], 'at': utc(), 'record': record,
                       'executions': [u for u in snapshot if u.get('kind') == 'db-sync-job'
                                      and u.get('instanceId') == value['fromInstanceId']], 'phase': 'requested'}
            atomic_json(event, payload)
            # A Windows venv launcher and the Python owner can be distinct
            # PIDs; membership of the exact owner in the old named Job Object
            # binds both without treating a reused launcher PID as ownership.
            terminate_job(record['jobName'], owner)
            atomic_json(event, {**payload, 'phase': 'signalled'})


def reconcile_interrupted(manager, value):
    import subprocess
    from pathlib import Path
    events = Path(value['fromRecord']['workerControlDir']) / 'recovery/interruptions'
    if not any(events.glob('*.json')):
        return
    runtime = manager.config.directory / 'queue-interruption' / value['id']
    runtime.mkdir(parents=True, exist_ok=True)
    spec = runtime / 'spec.json'
    result = runtime / 'result.json'
    atomic_json(spec, {'release': value['fromRecord']['release'], 'runtime': str(runtime),
        'result': str(result), 'control': value['fromRecord']['workerControlDir'],
        'environment': manager.config.environment, 'operator': value.get('interruptAuthorizedBy', 'operator'),
        'interruptCommand': value['id'], 'stoppedRecord': value['fromRecord']})
    with (runtime / 'action.log').open('ab') as output:
        completed = subprocess.run([str(Path(value['fromRecord']['release']) / 'backend/.venv/Scripts/python.exe'),
            str(Path(__file__).with_name('queue_inspection.py')), str(spec)], stdout=output,
            stderr=subprocess.STDOUT, timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if completed.returncode:
        raise RuntimeError('Interrupted queue attempt requires reconciliation; no new supervisor started')
