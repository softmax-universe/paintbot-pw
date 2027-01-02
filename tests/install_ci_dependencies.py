"""Dependency setup for an exclusive, disposable Actions workspace (not a test retry).

Nimby 0.2.4 can abort in a worker without releasing its global directory lock.
Give this process its own NIMBY_HOME, wait for each child to exit, then remove only
its empty lock. Failed checkouts are quarantined, never reset/cleaned in place.
Only lock-file packages absent at entry and named by a failed git command qualify.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def recover(workspace, home, output, eligible, quarantine):
    lock = home / "nimbylock"
    if lock.exists():
        lock.rmdir()  # deliberately refuse a nonempty lock or a symlink
    # Index belongs solely to this helper, not ~/.nimby or another process.
    index = home / "pkgs" / "packages"
    if index.exists() and not (index / "packages.json").is_file():
        shutil.move(str(index), str(quarantine / f"index-{time.time_ns()}"))
    failed = set(re.findall(r"git -C ([A-Za-z0-9_-]+) (?:fetch|checkout)\b", output))
    for name in sorted(failed & eligible):
        path = workspace / name
        if path.is_symlink() or not path.is_dir():
            continue
        target = quarantine / f"{name}-{time.time_ns()}"
        shutil.move(str(path), str(target))
        print(f"Quarantined failed new dependency {name}: {target}", flush=True)


def retry(command, workspace, home, eligible, quarantine, run=subprocess.run, sleep=time.sleep):
    for attempt in range(1, 4):
        result = run(command, cwd=workspace, env={**os.environ, "NIMBY_HOME": str(home)},
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        print(result.stdout, end="", flush=True)
        if result.returncode == 0:
            return 0
        if attempt == 3:
            return result.returncode
        recover(workspace, home, result.stdout, eligible, quarantine)
        print(f"Dependency attempt {attempt} failed; retrying in {attempt * 10}s", flush=True)
        sleep(attempt * 10)
    raise AssertionError("unreachable")


def install(repo):
    workspace = repo.parent
    names = {line.split()[0] for line in (repo / "nimby.lock").read_text().splitlines()
             if len(line.split()) == 4 and re.fullmatch(r"[A-Za-z0-9_-]+", line.split()[0])}
    eligible = {name for name in names if not (workspace / name).exists()
                and not (workspace / name).is_symlink()}
    # Do not reuse setup-nim's global lock/index, or touch the installed compiler.
    quarantine = Path(tempfile.mkdtemp(prefix="paintbot-failed-deps-"))
    # Leave git metadata for the disposable runner's teardown: Windows checkouts
    # contain read-only files, and cleanup must not turn success into a failure.
    home = Path(tempfile.mkdtemp(prefix="paintbot-nimby-"))
    for args in (["create"], ["install", str(repo / "polyworld.nimble")],
                 ["sync", str(repo / "nimby.lock")]):
        code = retry(["nimby", *args], workspace, home, eligible, quarantine)
        if code:
            return code
    return 0


if __name__ == "__main__":
    sys.exit(install(Path(__file__).resolve().parents[1]))
