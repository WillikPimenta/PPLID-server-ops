"""Validate reuse of an isolated failed build; never mark it built."""
from pathlib import Path
import subprocess
from .store import read_json
from . import processes


def validate_resume(release, full_sha, receipt):
    release, receipt = Path(release), Path(receipt)
    if not release.is_dir() or release.is_symlink() or release.is_junction():
        raise RuntimeError("Resume requires a physical existing release")
    previous = read_json(receipt)
    if (previous.get("phase") != "failed" or previous.get("success") is not False
            or previous.get("treeEmpty") is not True or previous.get("shaFull") != full_sha
            or Path(previous.get("release", "")).resolve() != release.resolve()):
        raise RuntimeError("Resume requires a failed contained build with an empty tree and matching identity")
    if not previous.get("owner") or processes.owned(previous["owner"]):
        raise RuntimeError("Previous build owner is live or unknown")
    flags = subprocess.CREATE_NO_WINDOW if __import__("os").name == "nt" else 0
    def git(*args):
        return subprocess.check_output(["git", "-C", str(release), *args], text=True, creationflags=flags).strip()
    if git("rev-parse", "HEAD") != full_sha:
        raise RuntimeError("Resume source commit mismatch")
    changed = git("diff", "--name-only", "HEAD").splitlines()
    allowed = {"automacoes/sistematest.egg-info/" + name for name in (
        "PKG-INFO", "SOURCES.txt", "dependency_links.txt", "entry_points.txt", "requires.txt", "top_level.txt")}
    if set(changed) - allowed or git("ls-files", "--others", "--exclude-standard"):
        raise RuntimeError("Resume source has changes outside generated editable-package metadata")
    if (release / "meta.json").exists() and read_json(release / "meta.json").get("built"):
        raise RuntimeError("Do not resume a completed artifact")
    return previous
