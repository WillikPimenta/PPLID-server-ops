"""No production configuration, collectors or network are used here."""
from pathlib import Path
import shutil
import subprocess
import sys
import venv

import pytest


@pytest.mark.parametrize('scenario', ['success', 'import_error', 'exit_code'])
@pytest.mark.parametrize('gui', [False, True])
def test_hidden_launcher_preserves_diagnostics_and_exit(tmp_path, scenario, gui):
    python = Path(sys.executable)
    if gui:
        python = python.with_name('pythonw.exe')
        if not python.is_file():
            pytest.skip('Windows GUI Python is required')
    root = tmp_path / 'console with spaces'
    tools = root / 'tools'
    tools.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / 'tools/run_console.py'
    shutil.copyfile(source, tools / 'run_console.py')
    scripts = {
        'success': "import sys\nassert sys.argv[1:]==['fake config.json','5191']\nprint('test console ready')\n",
        'import_error': "raise RuntimeError('test startup configuration missing')\n",
        'exit_code': "raise SystemExit(7)\n",
    }
    (root / 'server.py').write_text(scripts[scenario], encoding='utf-8')
    log = root / 'private logs/startup.log'
    completed = subprocess.run([str(python), str(tools / 'run_console.py'), '--startup-log', str(log),
                                'fake config.json', '5191'], timeout=15, capture_output=True)
    assert completed.returncode == {'success': 0, 'import_error': 1, 'exit_code': 7}[scenario]
    text = log.read_text(encoding='utf-8')
    assert {'success': 'test console ready', 'import_error': 'test startup configuration missing',
            'exit_code': 'Ops Console exited: 7'}[scenario] in text


def test_powershell_start_reports_original_error_and_log_path(tmp_path):
    powershell = shutil.which('powershell.exe')
    if not powershell:
        pytest.skip('Windows PowerShell required')
    source_root = Path(__file__).resolve().parents[2]
    root = tmp_path / 'isolated launcher'
    ops = root / 'ops-console'
    (ops / 'tools').mkdir(parents=True)
    (root / 'lib').mkdir()
    shutil.copyfile(source_root / 'start_ops_console.ps1', root / 'start_ops_console.ps1')
    shutil.copyfile(source_root / 'ops-console/tools/run_console.py', ops / 'tools/run_console.py')
    (root / 'lib/paths.ps1').write_text("function Get-PplidBaseDir { $PSScriptRoot | Split-Path -Parent }\n")
    (root / 'lib/port_utils.ps1').write_text(
        'function Get-PortListenOwnerPid { param($Port) return $null }\n'
        'function Clear-NetstatSnapshot {}\nfunction Test-PortListening { param($Port) return $false }\n')
    (ops / 'server.py').write_text("raise RuntimeError('startup-test-diagnostic')\n")
    config = root / 'fake config.json'
    config.write_text('{}')
    venv.EnvBuilder(with_pip=False, system_site_packages=True).create(ops / '.venv')
    completed = subprocess.run([powershell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
        str(root / 'start_ops_console.ps1'), '-OpsDir', str(ops), '-ConfigPath', str(config)],
        capture_output=True, timeout=30)
    assert completed.returncode != 0
    output = completed.stdout + completed.stderr
    assert b'startup-test-diagnostic' in output
    assert b'Log:' in output
    logs = list((ops / 'data/startup').glob('console-*.log'))
    assert len(logs) == 1 and 'startup-test-diagnostic' in logs[0].read_text(encoding='utf-8')
