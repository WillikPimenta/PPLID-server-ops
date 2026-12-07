"""Opt-in, cross-process admission and cooperative worker draining.

No process is terminated here. Unfinished/orphan leases fail closed. Only
supervised deployments set PPLID_WORKER_CONTROL_DIR; legacy execution is unchanged.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import json
import os
from pathlib import Path
import threading
import time
import uuid

_thread_lock = threading.RLock()
_startup_ready = threading.Event()
_inherited_token = None
_cycle_local = threading.local()


def ready():
    _startup_ready.set()


def _await_startup():
    if os.environ.get('PPLID_WORKER_STARTING') == '1':
        _startup_ready.wait()


class AdmissionClosed(RuntimeError):
    pass


def _identity(pid):
    import psutil
    p = psutil.Process(pid)
    return {'pid': p.pid, 'created': p.create_time(), 'exe': p.exe(), 'cmdline': p.cmdline()}


def _alive(identity):
    import psutil
    try:
        process = psutil.Process(identity['pid'])
        if process.create_time() != identity['created']:
            return False
        if process.exe() != identity['exe'] or process.cmdline() != identity['cmdline']:
            raise RuntimeError('Worker process identity changed; ownership is unconfirmed')
        return True
    except psutil.NoSuchProcess:
        return False


def _write(path, value):
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('w', encoding='utf-8') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(10):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(.03)
    finally:
        temp.unlink(missing_ok=True)


class Lease:
    def __init__(self, controller=None, path=None, token=None):
        self.controller, self.path, self.token = controller, path, token

    def close(self):
        if self.path is None:
            return
        with self.controller.lock():
            if not self.path.exists():
                evidence = self.controller.root / 'recovery' / (self.token + '.json')
                if evidence.exists() and json.loads(evidence.read_text(encoding='utf-8'))['unit']['token'] == self.token:
                    self.path = None
                    return
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if value['token'] != self.token:
                raise RuntimeError('Worker lease identity changed; preserving record')
            if value.get('completion') and value.get('accountingReady'):
                archive = self.controller.root / 'recovery' / (self.token + '.json')
                archive.parent.mkdir(exist_ok=True)
                _write(archive, {'reason': 'job-object-empty', 'at': time.time(), 'unit': value})
            self.path.unlink()
        self.path = None

    def __enter__(self):
        return self

    def bind_child(self, pid):
        import psutil
        with self.controller.lock():
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if value['token'] != self.token:
                raise RuntimeError('Launch intent identity changed')
            value['child'] = {'pid': pid, 'created': psutil.Process(pid).create_time()}
            _write(self.path, value)

    def evidence(self, **fields):
        with self.controller.lock():
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if value['token'] != self.token:
                raise RuntimeError('Worker lease changed; evidence refused')
            value.update(fields)
            _write(self.path, value)

    def __exit__(self, *error):
        self.close()


class Controller:
    def __init__(self, root, owner_group=None):
        self.root = Path(root)
        self.owner_group = owner_group
        self.state = self.root / 'state.json'
        self.units = self.root / 'units'

    @contextmanager
    def lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with _thread_lock, (self.root / 'admission.lock').open('a+b') as stream:
            stream.seek(0, 2)
            if not stream.tell():
                stream.write(b'0')
                stream.flush()
            deadline = time.monotonic() + 10
            while True:
                stream.seek(0)
                try:
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError('Worker admission lock busy')
                    time.sleep(.02)
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

    def read(self):
        value = json.loads(self.state.read_text(encoding='utf-8'))
        if value.get('schemaVersion') != 1 or value.get('phase') not in ('starting', 'open', 'quiescing', 'stopped'):
            raise RuntimeError('Invalid worker admission state')
        return value

    def initialize(self, instance, predecessor=None):
        with self.lock():
            self.units.mkdir(exist_ok=True)
            if predecessor:
                state = self.read()
                if state['instanceId'] != predecessor or state['phase'] not in ('quiescing', 'stopped'):
                    raise RuntimeError('Predecessor must close admission before staging a successor')
                if state.get('pendingInstance') not in (None, instance):
                    raise RuntimeError('Another successor is already staged')
                state['pendingInstance'] = instance
                _write(self.state, state)
                return
            if list(self.units.glob('*.json')):
                raise RuntimeError('Unfinished worker leases exist; restart refused')
            if self.state.exists() and self.read()['phase'] != 'stopped':
                raise RuntimeError('Previous worker generation is not stopped')
            retired = self.read().get('retiredGroups', []) if self.state.exists() else []
            _write(self.state, {'schemaVersion': 1, 'instanceId': instance, 'phase': 'starting', 'retiredGroups': retired})

    def open(self, instance):
        with self.lock():
            state = self.read()
            if state.get('pendingInstance') == instance:
                state.setdefault('drainingInstances', []).append(state['instanceId'])
                state.update(instanceId=instance, phase='starting')
                state.pop('pendingInstance')
            if state['instanceId'] != instance or state['phase'] != 'starting':
                raise RuntimeError('Worker generation cannot open admission')
            state['phase'] = 'open'
            state['owner'] = _identity(os.getpid())
            _write(self.state, state)

    def request(self, instance):
        with self.lock():
            state = self.read()
            if instance in state.get('drainingInstances', []) or state.get('pendingInstance') == instance:
                return
            if state['instanceId'] != instance:
                raise RuntimeError('Worker generation mismatch')
            if state['phase'] != 'stopped':
                state['phase'] = 'quiescing'
                _write(self.state, state)

    def requested(self):
        try:
            state = self.read()
            return (state['phase'] != 'open' or self.owner_group in state.get('drainingInstances', [])
                    or self.owner_group in state.get('retiredGroups', [])
                    or not _alive(state['owner']))
        except Exception:
            return True

    def retire(self, owner_group):
        if not owner_group:
            raise ValueError('A concrete worker owner group is required')
        with self.lock():
            state = self.read()
            state['retiredGroups'] = list(dict.fromkeys(state.get('retiredGroups', []) + [owner_group]))
            _write(self.state, state)

    def reserve(self, kind, *, unique=False):
        with self.lock():
            state = self.read()
            if (state['phase'] != 'open' or self.owner_group in state.get('drainingInstances', [])
                    or self.owner_group in state.get('retiredGroups', [])
                    or not _alive(state['owner'])):
                raise AdmissionClosed('Execuções em manutenção; aguarde a conclusão da drenagem.')
            if unique and any(json.loads(path.read_text(encoding='utf-8'))['kind'] == kind for path in self.units.glob('*.json')):
                raise AdmissionClosed('O serviço já possui um executor registrado.')
            token = uuid.uuid4().hex
            path = self.units / (token + '.json')
            _write(path, {'token': token, 'kind': kind, 'instanceId': state['instanceId'], 'group': self.owner_group,
                          'owner': _identity(os.getpid()), 'parentToken': _inherited_token,
                          'admittedAt': time.time()})
            return Lease(self, path, token)

    def status(self):
        with self.lock():
            state = self.read()
            units = [json.loads(path.read_text(encoding='utf-8')) for path in self.units.glob('*.json')]
            for value in units:
                if (value.get('instanceId') not in [state['instanceId'], *state.get('drainingInstances', [])]
                        or not value.get('token') or not value.get('owner')):
                    raise RuntimeError('Invalid or foreign worker lease; preserving records')
            return {**state, 'units': [{'kind': u['kind'], 'token': u['token'], 'group': u.get('group'),
                    'instanceId': u['instanceId'], 'ownerAlive': _alive(u['owner'])} for u in units]}

    def recover_finished(self, instance):
        """Reclaim only durable, complete Job Object accounting. Never replay work.

        Missing launch binding, legacy unnamed jobs and inaccessible accounting
        remain blockers, even if every PID observed by a caller is gone.
        """
        recovered = []
        with self.lock():
            state = self.read()
            if instance not in [state['instanceId'], *state.get('drainingInstances', [])]:
                raise RuntimeError('Recovery generation mismatch')
            for path in self.units.glob('*.json'):
                unit = json.loads(path.read_text(encoding='utf-8'))
                if unit.get('instanceId') != instance:
                    continue
                if path.stem != unit.get('token'):
                    raise RuntimeError('Malformed worker record; preserve evidence')
                proof = unit
                parent_token = unit.get('parentToken')
                if parent_token:
                    if len(parent_token) != 32 or any(c not in '0123456789abcdef' for c in parent_token):
                        raise RuntimeError('Invalid containment proof; records preserved')
                    parent_path = self.units / (parent_token + '.json')
                    archive_path = self.root / 'recovery' / (parent_token + '.json')
                    if parent_path.exists():
                        proof = json.loads(parent_path.read_text(encoding='utf-8'))
                    elif archive_path.exists():
                        proof = json.loads(archive_path.read_text(encoding='utf-8'))['unit']
                    else:
                        continue
                    if (proof.get('instanceId') != instance or proof.get('claimed') != unit['owner']):
                        continue
                name = proof.get('jobName')
                if not proof.get('accountingReady') or name != 'Local\\PPLID-worker-' + proof['token']:
                    continue
                # Creation time makes PID reuse harmless. AccessDenied propagates.
                import psutil
                live = False
                for identity in ([unit['owner']] if parent_token else []) + [proof.get(key) for key in ('child', 'claimed')]:
                    if identity:
                        try:
                            live |= psutil.Process(identity['pid']).create_time() == identity['created']
                        except psutil.NoSuchProcess:
                            pass
                active = _named_job_active(name)
                if live or active not in (0, None) or (active is None and not proof.get('completion')):
                    continue
                archive = self.root / 'recovery' / (unit['token'] + '.json')
                archive.parent.mkdir(exist_ok=True)
                if archive.exists():
                    if json.loads(archive.read_text(encoding='utf-8'))['unit'] != unit:
                        raise RuntimeError('Recovery evidence changed; preserve record')
                else:
                    _write(archive, {'reason': 'verified-job-object-empty', 'at': time.time(),
                                     'bootTime': psutil.boot_time(), 'unit': unit})
                path.unlink()
                recovered.append(unit['token'])
        return recovered

    def consume_inherited(self, token):
        """Claim already admitted work, including when quiescing won the race
        against interpreter startup. The capability is single-use and bound
        to the suspended child (or its venv interpreter descendant).
        """
        import psutil
        global _inherited_token
        if len(token) != 32 or any(c not in '0123456789abcdef' for c in token):
            raise AdmissionClosed('Invalid inherited worker admission')
        with self.lock():
            path = self.units / (token + '.json')
            value = json.loads(path.read_text(encoding='utf-8'))
            state = self.read()
            if (value['instanceId'] not in [state['instanceId'], *state.get('drainingInstances', [])]
                    or value.get('group') != self.owner_group):
                raise AdmissionClosed('Inherited worker generation mismatch')
            child = value['child']
            chain = [psutil.Process(), *psutil.Process().parents()]
            if not any(p.pid == child['pid'] and p.create_time() == child['created'] for p in chain):
                raise AdmissionClosed('Inherited worker process ownership mismatch')
            if value.get('claimed'):
                raise AdmissionClosed('Worker admission was already claimed')
            value['claimed'] = _identity(os.getpid())
            _write(path, value)
            _inherited_token = token

    def confirm_stopped(self, instance):
        with self.lock():
            state = self.read()
            if state.get('pendingInstance') == instance:
                if any(json.loads(p.read_text(encoding='utf-8'))['instanceId'] == instance
                       for p in self.units.glob('*.json')):
                    raise RuntimeError('Pending generation still has work')
                state.pop('pendingInstance')
                state.setdefault('drainingInstances', []).append(instance)
                _write(self.state, state)
                return
            if instance in state.get('drainingInstances', []):
                if any(json.loads(p.read_text(encoding='utf-8'))['instanceId'] == instance
                       for p in self.units.glob('*.json')):
                    raise RuntimeError('Work is still running or orphaned; shutdown unconfirmed')
                # Retain the fencing tombstone: stale processes may never admit again.
                return
            if state['instanceId'] != instance or state['phase'] not in ('quiescing', 'stopped'):
                raise RuntimeError('Worker generation cannot confirm shutdown')
            if list(self.units.glob('*.json')):
                raise RuntimeError('Work is still running or orphaned; shutdown unconfirmed')
            state['phase'] = 'stopped'
            _write(self.state, state)


def current():
    root = os.environ.get('PPLID_WORKER_CONTROL_DIR')
    return Controller(root, os.environ.get('PPLID_WORKER_OWNER')) if root else None


def requested():
    control = current()
    return control.requested() if control else False


def wait(seconds, event=None):
    """Interrupt idle waiting only. Never set a bot's cancellation event."""
    if current() is None:
        if event is not None:
            return event.wait(seconds)
        time.sleep(seconds)
        return False
    deadline = time.monotonic() + max(0, seconds)
    while time.monotonic() < deadline:
        if requested() or (event is not None and event.is_set()):
            return True
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    return requested() or (event is not None and event.is_set())


def managed(function):
    @wraps(function)
    def run(*args, **kwargs):
        _await_startup()
        control = current()
        if control is None:
            return function(*args, **kwargs)
        inherited = os.environ.pop('PPLID_WORKER_ADMITTED_TOKEN', None)
        if inherited:
            control.consume_inherited(inherited)
            # The launching lease stays held until the entire Job Object exits.
            return function(*args, **kwargs)
        while True:
            try:
                lease = control.reserve(function.__module__ + '.' + function.__name__, unique=True)
                break
            except AdmissionClosed:
                if control.requested():
                    return None
                time.sleep(.1)  # Predecessor still owns this continuous service.
        with lease:
            return function(*args, **kwargs)
    return run


@contextmanager
def cycle(kind, *, unique=False):
    _await_startup()
    control = current()
    if control is None:
        yield True
        return
    while True:
        try:
            lease = control.reserve(kind, unique=unique)
            break
        except AdmissionClosed:
            if not unique or control.requested():
                yield False
                return
            time.sleep(.1)
    with lease:
        previous = getattr(_cycle_local, 'lease', None)
        _cycle_local.lease = lease
        try:
            yield True
        finally:
            _cycle_local.lease = previous


def execution_evidence(**values):
    """Persist business attempt correlation inside the admitted execution."""
    lease = getattr(_cycle_local, 'lease', None)
    if lease is not None:
        lease.evidence(execution=values)


def popen(*args, _factory=None, _kind='subprocess', _unique=False, **kwargs):
    """Retain admission until the child and observed descendants exit.

    The launch intent is written BEFORE Popen. If this process dies in that
    window, its lease stays as an explicit blocker; it is never guessed away.
    """
    import subprocess
    control = current()
    factory = _factory or subprocess.Popen
    if control is None:
        return factory(*args, **kwargs)
    if os.name != 'nt':
        raise RuntimeError('Managed subprocess draining requires Windows Job Objects')
    lease = control.reserve(_kind, unique=_unique)
    try:
        name = 'Local\\PPLID-worker-' + lease.token
        lease.evidence(jobName=name)
        group = _WindowsJob(name)
    except BaseException:
        lease.close()  # No process-creation call has happened.
        raise
    try:
        # Assign a suspended process before any application code can spawn a
        # child. The job has NO kill-on-close / time / memory / UI restrictions.
        kwargs['creationflags'] = kwargs.get('creationflags', 0) | 0x00000004
        environment = dict(kwargs.get('env') or os.environ)
        environment['PPLID_WORKER_ADMITTED_TOKEN'] = lease.token
        kwargs['env'] = environment
        process = factory(*args, **kwargs)
    except BaseException:
        group.close()
        # The factory may have failed after CreateProcess. Keep the launch
        # intent rather than assuming that no suspended child was created.
        raise
    try:
        lease.bind_child(process.pid)
        group.assign_and_resume(process, before_resume=lambda: lease.evidence(accountingReady=True))
    except BaseException:
        if group.resume_attempted:
            group.close()
            raise RuntimeError(f'Child launch state is uncertain (pid={process.pid}); lease preserved')
        # This handle belongs to the suspended process just created here; no
        # business code has run and there is no PID lookup or process-tree kill.
        process.terminate()
        process.wait(timeout=10)
        group.close()
        lease.close()
        raise
    def watch():
        try:
            # Job accounting includes descendants even if their parent exits
            # between polls. Never infer completion just from the launcher PID.
            while group.active():
                time.sleep(.1)
            lease.evidence(completion={'reason': 'job-object-empty', 'at': time.time()})
            lease.close()
            process._pplid_drain_complete.set()
        except Exception:
            # Keep the durable intent on any uncertainty, including AccessDenied.
            import logging
            logging.exception('Worker subprocess ownership is unconfirmed; lease preserved')
        finally:
            group.close()
    # A short-lived drain may launch its successor immediately before exiting.
    # Keep the owner alive until the child and its descendants release the lease.
    process._pplid_drain_complete = threading.Event()
    threading.Thread(target=watch, name='worker-child-lease', daemon=False).start()
    return process


def run_process(*args, _factory=None, _kind='subprocess', _unique=False, **kwargs):
    import subprocess
    if current() is None:
        return subprocess.run(*args, **kwargs)
    timeout = kwargs.pop('timeout', None)
    check = kwargs.pop('check', False)
    process = popen(*args, _factory=_factory, _kind=_kind, _unique=_unique, **kwargs)
    # Unlike subprocess.run(timeout=...), timeout never kills admitted work.
    code = process.wait(timeout=timeout)
    if check and code:
        raise subprocess.CalledProcessError(code, args[0])
    return subprocess.CompletedProcess(args[0], code)


class _WindowsJob:
    """Accounting only: closing this handle never terminates running work."""
    def __init__(self, name=None):
        import ctypes
        self.ctypes = ctypes
        k = self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.AssignProcessToJobObject.restype = ctypes.c_int
        k.QueryInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
        k.QueryInformationJobObject.restype = ctypes.c_int
        k.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        k.OpenThread.restype = ctypes.c_void_p
        k.ResumeThread.argtypes = [ctypes.c_void_p]
        k.ResumeThread.restype = ctypes.c_uint32
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        self.handle = k.CreateJobObjectW(None, name)
        self.resume_attempted = False
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def assign_and_resume(self, process, before_resume=lambda: None):
        import psutil
        c, k = self.ctypes, self.kernel
        if not k.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise c.WinError(c.get_last_error())
        before_resume()
        threads = psutil.Process(process.pid).threads()
        if len(threads) != 1:
            raise RuntimeError('Suspended child primary thread could not be verified')
        thread = k.OpenThread(0x0002, False, threads[0].id)
        if not thread:
            raise c.WinError(c.get_last_error())
        try:
            self.resume_attempted = True
            previous = k.ResumeThread(thread)
            if previous == 0xFFFFFFFF:
                raise c.WinError(c.get_last_error())
            if previous != 1:
                raise RuntimeError('Unexpected suspend count on unstarted child')
        finally:
            k.CloseHandle(thread)

    def active(self):
        c = self.ctypes
        class Accounting(c.Structure):
            _fields_ = [('user', c.c_longlong), ('kernel', c.c_longlong),
                        ('periodUser', c.c_longlong), ('periodKernel', c.c_longlong),
                        ('faults', c.c_uint32), ('total', c.c_uint32),
                        ('active', c.c_uint32), ('terminated', c.c_uint32)]
        info = Accounting()
        if not self.kernel.QueryInformationJobObject(self.handle, 1, c.byref(info), c.sizeof(info), None):
            raise c.WinError(c.get_last_error())
        return info.active

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def _named_job_active(name):
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_wchar_p]
    kernel.OpenJobObjectW.restype = ctypes.c_void_p
    # Query-only. Windows may remove the name after the last handle closes while
    # work still runs. Missing accounting is UNKNOWN, never proof of completion.
    handle = kernel.OpenJobObjectW(0x0004, False, name)
    if not handle:
        error = ctypes.get_last_error()
        if error == 2:
            return None
        raise ctypes.WinError(error)
    job = _WindowsJob.__new__(_WindowsJob)
    job.ctypes, job.kernel, job.handle = ctypes, kernel, handle
    kernel.QueryInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                                ctypes.c_uint32, ctypes.c_void_p]
    kernel.QueryInformationJobObject.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    try:
        return job.active()
    finally:
        job.close()
