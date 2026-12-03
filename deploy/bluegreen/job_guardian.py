"""Independent accounting witness. Holds a query handle, never signals work."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import time


def account(job, receipt, status, name, root, *, write, identity, clock=time.time, sleep=time.sleep):
    """Heartbeat is diagnostic only. Completion still requires empty accounting."""
    last = float('-inf')
    while True:
        active = job.active()
        now = clock()
        if now - last >= 5:
            write(status, {'jobName': name, 'root': root, 'guardian': identity,
                           'heartbeatAt': now, 'activeProcesses': active})
            last = now
        if not active:
            write(receipt, {'complete': True, 'jobName': name, 'root': root, 'at': now})
            return
        sleep(.1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--handle', type=int, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--job', required=True)
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--created', type=float, required=True)
    parser.add_argument('--status', type=Path, required=True)
    args = parser.parse_args()
    # Import only the pure OS accounting implementation, never Django/settings.
    from worker_protocol import _WindowsJob, _write
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.QueryInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                                ctypes.c_uint32, ctypes.c_void_p]
    kernel.QueryInformationJobObject.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    job = _WindowsJob.__new__(_WindowsJob)
    job.ctypes, job.kernel, job.handle = ctypes, kernel, args.handle
    try:
        import psutil
        me = psutil.Process()
        account(job, args.receipt, args.status, args.job,
                {'pid': args.pid, 'created': args.created}, write=_write,
                identity={'pid': me.pid, 'created': me.create_time()})
    finally:
        job.close()


if __name__ == '__main__':
    main()
