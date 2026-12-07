"""Load the release's pure admission protocol without importing Django/bots."""
import hashlib
from pathlib import Path

from .store import read_json
from .worker_protocol import Controller

CONTRACT = {'schemaVersion': 1, 'admission': 'app.core.worker_drain', 'shutdown': 'drain-without-termination',
            'supervisorControl': 'account-json-v1'}

# The previous reviewed implementation has identical admission/storage APIs.
# Keep it accepted while an old web slot or supervisor remains pinned during
# the rolling upgrade to non-daemon child watchers. Unknown edits still fail.
PREVIOUS_PROTOCOL_SHA256 = '18eee816f5d506b77551ceba5645ef25045e5adf21479e1bcd33f211c2d747cd'
PINNED_PROTOCOL_SHA256 = 'c134669530467cfcab18de43857511cf1c7228ffe774bc6b1156e680cbf1a8ca'
HANDOFF_PROTOCOL_SHA256 = '435978788fa8a797949af4464e942d93d5e3ddb8edf0a6aed8c83f46412b7f51'
TIMESTAMP_PROTOCOL_SHA256 = '48463ccc9be478587b30cf23be183464d6fd57da08cde1256a84e7370580d1a8'
PRE_PID_REUSE_FIX_SHA256 = '1fd09f6d390448e662160aa9f9b3bbbc1d38ca9816f9c70d9991a22f1ca55e88'


def controller(release, directory):
    release = Path(release).resolve()
    if read_json(release / 'scripts/deploy/bluegreen-workers-contract.json') != CONTRACT:
        raise RuntimeError('Cooperative worker drain and supervisor control account-json-v1 contracts are required')
    source = release / 'automacoes/app/core/worker_drain.py'
    if not source.is_file() or source.is_symlink() or not source.resolve().is_relative_to(release):
        raise RuntimeError('Worker admission protocol must be a physical release file')
    # The application vendors this standalone protocol. Verify the paired
    # version without executing application imports in the orchestrator.
    canonical = Path(__file__).with_name('worker_protocol.py')
    normalize = lambda path: path.read_bytes().replace(b'\r\n', b'\n')
    supported = {hashlib.sha256(normalize(canonical)).hexdigest(), PREVIOUS_PROTOCOL_SHA256,
                     PINNED_PROTOCOL_SHA256, HANDOFF_PROTOCOL_SHA256, TIMESTAMP_PROTOCOL_SHA256,
                     PRE_PID_REUSE_FIX_SHA256}
    if hashlib.sha256(normalize(source)).hexdigest() not in supported:
        raise RuntimeError('Application worker protocol differs from the reviewed ops version')
    bridge = release / 'backend/apps/automacoes/supervisor_control.py'
    if not bridge.is_file() or bridge.is_symlink() or not bridge.resolve().is_relative_to(release):
        raise RuntimeError('Supervisor control must be a physical release file')
    if hashlib.sha256(normalize(bridge)).digest() != hashlib.sha256(normalize(Path(__file__).with_name('supervisor_control.py'))).digest():
        raise RuntimeError('Application supervisor control differs from the reviewed ops version')
    return Controller(directory)


def verify_stopped(record):
    path = record.get('stoppedFile')
    if record.get('protocol') != 'worker-drain-v1' or not path or not Path(path).is_file():
        raise RuntimeError('Cooperative shutdown receipt missing; replacement refused')
    receipt = read_json(Path(path))
    if (receipt.get('drained') is not True or receipt.get('instanceId') != record.get('instanceId')
            or receipt.get('sha') != record.get('sha')):
        raise RuntimeError('Worker shutdown receipt identity mismatch')
    control = controller(record['release'], record['workerControlDir'])
    status = control.status()
    retired = record['instanceId'] in status.get('drainingInstances', [])
    if ((not retired and (status['phase'] != 'stopped' or status['instanceId'] != record['instanceId']))
            or any(u['instanceId'] == record['instanceId'] for u in status['units'])):
        raise RuntimeError('Worker admission has not confirmed complete draining')
    return receipt


def recover_crashed(record):
    """Reconcile a dead generation using reboot or durable tree accounting.

    Same-boot legacy launches without descendant proof remain blocked.
    """
    from .orphan_recovery import recover_after_reboot
    control = controller(record['release'], record['workerControlDir'])
    from .orphan_recovery import recover_same_boot
    import psutil
    from datetime import datetime
    if datetime.fromisoformat(record['startedAt']).timestamp() >= psutil.boot_time():
        return recover_same_boot(record, control)
    return recover_after_reboot(record, control)


def supports_overlap(release):
    source = Path(release) / 'automacoes/app/core/worker_drain.py'
    canonical = Path(__file__).with_name('worker_protocol.py')
    return source.is_file() and source.read_bytes().replace(b'\r\n', b'\n') == canonical.read_bytes().replace(b'\r\n', b'\n')
