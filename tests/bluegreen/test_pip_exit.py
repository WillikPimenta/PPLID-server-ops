"""PS 5.1 must retain native success and failure without guessing from stdout."""
import os
from pathlib import Path
import subprocess
import sys
import pytest

ROOT = Path(__file__).resolve().parents[2]

@pytest.mark.parametrize("expected", [0, 7])
def test_native_pip_exit_is_preserved(tmp_path, expected):
    module = tmp_path / "pip"
    module.mkdir()
    (module / "__init__.py").write_text("")
    (module / "__main__.py").write_text(
        "import os,sys\ncode=int(os.environ['FAKE_PIP_EXIT'])\n"
        "if code: print('Successfully installed fake; deliberate failure')\n"
        "sys.exit(code)\n")
    script = tmp_path / "check.ps1"
    script.write_text(r'''param($DepsScript,$PythonExe,$FixtureRoot,[int]$Expected)
$ErrorActionPreference='Stop'
. $DepsScript
function Initialize-PplidPipCache { return $FixtureRoot }
function Write-PipOutputToDeployLog { param($Environment,$RunId,$LogName,$Lines) }
function Write-PipProgressMarkers { param($Environment,$RunId,$LogName,$Lines) }
$env:PYTHONPATH=$FixtureRoot
$env:FAKE_PIP_EXIT=[string]$Expected
$r=Invoke-PplidPipInstall -VenvPython $PythonExe -Args @('ignored') -Environment MAIN -TimeoutSec 20
if($r.exitCode -ne $Expected){throw "Native exit code was lost"}
Write-Output $r.exitCode
''', encoding="utf-8")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
        "-DepsScript", str(ROOT / "deploy/lib/deps_cache.ps1"), "-PythonExe", sys.executable,
        "-FixtureRoot", str(tmp_path), "-Expected", str(expected)], capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == str(expected)
