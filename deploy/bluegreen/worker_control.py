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
    supported = {hashlib.sha256(normalize(canonical)).hexdigest(), PREVIOUS_PROTOCOL_SHA256}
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
    if status['phase'] != 'stopped' or status['instanceId'] != record['instanceId'] or status['units']:
        raise RuntimeError('Worker admission has not confirmed complete draining')
    return receipt


def recover_crashed(record):
    """Reconcile a dead pre-reboot generation without terminating processes.

    Same-boot crashes remain blocked because old unnamed Job Objects cannot
    prove that all descendants exited after the supervisor disappeared.
    """
    from .orphan_recovery import recover_after_reboot
    control = controller(record['release'], record['workerControlDir'])
    return recover_after_reboot(record, control)
