import hashlib
import json
from pathlib import Path

import pytest

from deploy.bluegreen.worker_control import CONTRACT, PREVIOUS_PROTOCOL_SHA256, PINNED_PROTOCOL_SHA256, HANDOFF_PROTOCOL_SHA256, controller


@pytest.fixture
def release(tmp_path):
    source = Path(__file__).resolve().parents[2] / 'deploy/bluegreen'
    (tmp_path / 'scripts/deploy').mkdir(parents=True)
    (tmp_path / 'scripts/deploy/bluegreen-workers-contract.json').write_text(json.dumps(CONTRACT))
    protocol = tmp_path / 'automacoes/app/core/worker_drain.py'
    protocol.parent.mkdir(parents=True)
    protocol.write_bytes((source / 'worker_protocol.py').read_bytes())
    bridge = tmp_path / 'backend/apps/automacoes/supervisor_control.py'
    bridge.parent.mkdir(parents=True)
    bridge.write_bytes((source / 'supervisor_control.py').read_bytes())
    return tmp_path, protocol


def test_current_protocol_is_accepted(release):
    root, _ = release
    assert controller(root, root / 'control').root == root / 'control'


def test_protocol_before_admission_timestamps_remains_reviewed(release):
    root, source = release
    text = (Path(__file__).parent / 'fixtures/worker_protocol_timestamp.txt').read_text(encoding='utf-8').replace(
        "'parentToken': _inherited_token,\n                          'admittedAt': time.time()})",
        "'parentToken': _inherited_token})")
    assert hashlib.sha256(text.encode()).hexdigest() == HANDOFF_PROTOCOL_SHA256
    source.write_text(text, encoding='utf-8')
    assert controller(root, root / 'control').root == root / 'control'


def test_pinned_non_daemon_protocol_is_accepted_from_original_bytes(release):
    root, source = release
    original = (Path(__file__).parent / 'fixtures/worker_protocol_pinned.txt').read_bytes().replace(b'\r\n', b'\n')
    assert hashlib.sha256(original).hexdigest() == PINNED_PROTOCOL_SHA256
    source.write_bytes(original)
    assert controller(root, root / 'control').root == root / 'control'


def test_previous_protocol_is_accepted_for_pinned_slots(release):
    root, source = release
    text = (Path(__file__).parent / 'fixtures/worker_protocol_pinned.txt').read_text(encoding='utf-8').replace(
        '    # A short-lived drain may launch its successor immediately before exiting.\n'
        '    # Keep the owner alive until the child and its descendants release the lease.\n'
        '    threading.Thread(target=watch, name=\'worker-child-lease\', daemon=False).start()',
        '    threading.Thread(target=watch, name=\'worker-child-lease\', daemon=True).start()')
    assert hashlib.sha256(text.encode()).hexdigest() == PREVIOUS_PROTOCOL_SHA256
    source.write_text(text, encoding='utf-8')
    assert controller(root, root / 'control').root == root / 'control'


def test_unreviewed_protocol_is_still_rejected(release):
    root, source = release
    source.write_text(source.read_text(encoding='utf-8') + '\n# unreviewed modification\n', encoding='utf-8')
    with pytest.raises(RuntimeError, match='differs from the reviewed'):
        controller(root, root / 'control')


def test_bridge_integrity_is_not_relaxed(release):
    root, _ = release
    bridge = root / 'backend/apps/automacoes/supervisor_control.py'
    bridge.write_text('# invalid', encoding='utf-8')
    with pytest.raises(RuntimeError, match='supervisor control differs'):
        controller(root, root / 'control')
