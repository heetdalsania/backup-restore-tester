"""Run one restore test: restore into a throwaway sandbox, check freshness, run checks, record, clean up."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import backends
from .checks import CheckResult, run_check
from .config import Backup, Check
from .proc import run_group


@dataclass
class RunResult:
    backup: str
    ok: bool
    started: str
    seconds: float
    snapshot_id: str | None = None
    snapshot_time: str | None = None
    snapshot_age_hours: float | None = None
    restored_files: int = 0
    restored_bytes: int = 0
    restore_seconds: float | None = None
    error: str | None = None
    checks: list[CheckResult] = field(default_factory=list)
    sandbox: str | None = None
    cleanup_error: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["checks"] = [asdict(c) for c in self.checks]
        return d


def _tree_size(root: Path) -> tuple[int, int]:
    n = size = 0
    for dirpath, _, files in os.walk(root):
        for f in files:
            p = Path(dirpath) / f
            if not p.is_symlink():
                n += 1
                size += p.stat().st_size
    return n, size


def _docker_check(backup: Backup, c: Check, root: Path) -> CheckResult:
    """Run a command check inside a container with the restored tree mounted read-write at /restore."""
    start = time.monotonic()
    binary = backup.opt("docker_binary", "docker")
    container = f"backup-restore-tester-{uuid.uuid4().hex[:12]}"
    user = backup.opt("docker_user")
    cmd = [
        binary, "run", "--rm", "--name", container, "--network", backup.opt("docker_network", "none"),
        *(["--user", str(user)] if user else []),
        "-v", f"{root}:/restore", "-w", "/restore", "-e", "RESTORE_ROOT=/restore",
        backup.docker_image, "/bin/sh", "-c", c.options["run"],
    ]
    timeout = int(c.options.get("timeout", 600))
    try:
        proc = run_group(cmd, timeout=timeout)
    except FileNotFoundError:
        return CheckResult(c.label(), False, f"{binary} not found", 0.0)
    except BaseException as e:
        # Stopping the docker client does not stop the container, so remove it by name.
        _quiet([binary, "rm", "-f", container])
        if not isinstance(e, subprocess.TimeoutExpired):
            raise
        return CheckResult(c.label(), False, f"timed out after {timeout}s", float(timeout))
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    tail = lines[-1] if lines else ""
    ok = proc.returncode == 0
    expect = c.options.get("expect_output")
    if ok and expect is not None and expect not in proc.stdout:
        ok, tail = False, f"output did not contain {expect!r}"
    detail = f"exit {proc.returncode}" + (f": {tail}" if tail else "")
    return CheckResult(c.label(), ok, detail, round(time.monotonic() - start, 3))


def _quiet(cmd: list[str]) -> None:
    try:
        run_group(cmd, timeout=60)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _remove_sandbox(backup: Backup, sandbox: Path) -> str | None:
    """Delete the sandbox. Returns a warning if restored data is still on disk afterwards."""

    def unlock(func, path, _exc):
        # Restored directories can be read-only, which stops their contents being deleted.
        for p in (os.path.dirname(path), path):
            try:
                if not os.path.islink(p):
                    os.chmod(p, stat.S_IRWXU)
            except OSError:
                pass
        try:
            # A directory that could not be listed still has its contents, so start it again.
            shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)
        except OSError:
            pass

    for _ in range(2):
        if sys.version_info >= (3, 12):
            shutil.rmtree(sandbox, onexc=unlock)
        else:
            shutil.rmtree(sandbox, onerror=unlock)
        if not sandbox.exists():
            return None
        if backup.sandbox == "docker":
            # Files a container wrote as root can only be deleted as root, so let a container do it.
            _quiet([backup.opt("docker_binary", "docker"), "run", "--rm", "--network", "none", "--user", "0",
                    "--entrypoint", "/bin/sh", "-v", f"{sandbox}:/sandbox", backup.docker_image,
                    "-c", "rm -rf /sandbox/restore"])
    return f"could not delete the sandbox; restored data is still at {sandbox}"


def run_test(backup: Backup, now: datetime | None = None) -> RunResult:
    now = now or datetime.now(timezone.utc)
    t0 = time.monotonic()
    result = RunResult(backup=backup.name, ok=False, started=now.isoformat(timespec="seconds"), seconds=0.0)

    try:
        if backup.sandbox_root:
            Path(backup.sandbox_root).mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", backup.name)
        sandbox = Path(tempfile.mkdtemp(prefix=f"backup-restore-tester-{safe_name}-", dir=backup.sandbox_root))
        target = sandbox / "restore"
        target.mkdir()
    except OSError as e:
        result.error = f"could not create the sandbox: {e}"
        if backup.on_failure:
            _notify(backup.on_failure, result)
        return result
    result.sandbox = str(sandbox)
    try:
        try:
            restoring = time.monotonic()
            restored = backends.restore(backup, target)
            result.restore_seconds = round(time.monotonic() - restoring, 1)
        except backends.RestoreError as e:
            result.error = f"restore failed: {e}"
            return result
        except Exception as e:  # an unexpected failure is still a failed test, never a crash
            result.error = f"restore failed: {type(e).__name__}: {e}"
            return result
        snap = restored.snapshot
        result.snapshot_id = snap.id
        if snap.time:
            result.snapshot_time = snap.time.isoformat(timespec="seconds")
            result.snapshot_age_hours = round((now - snap.time).total_seconds() / 3600, 2)
        result.restored_files, result.restored_bytes = _tree_size(restored.root)

        if result.restored_files == 0 and not backup.opt("allow_empty", False):
            result.error = "restore produced no files"
            return result

        if backup.max_age_hours is not None:
            if result.snapshot_age_hours is None:
                result.checks.append(CheckResult("freshness", False, "snapshot time unknown, cannot check max_age_hours"))
            else:
                age = result.snapshot_age_hours
                if age < -1:  # a clock or time-zone fault would otherwise hide a stale backup
                    fresh, detail = False, f"snapshot time is {-age:.1f} h in the future"
                else:
                    fresh = age <= backup.max_age_hours
                    detail = f"newest snapshot is {age:.1f} h old (limit {backup.max_age_hours:g} h)"
                result.checks.append(CheckResult("freshness", fresh, detail))

        for c in backup.checks:
            if backup.sandbox == "docker" and c.type == "command":
                result.checks.append(_docker_check(backup, c, restored.root))
            else:
                result.checks.append(run_check(c, restored.root, backup.opt("docker_binary", "docker")))

        result.ok = all(c.ok for c in result.checks)
        return result
    finally:
        result.seconds = round(time.monotonic() - t0, 3)
        if backup.keep_sandbox or (not result.ok and backup.opt("keep_on_failure", False)):
            pass
        else:
            result.cleanup_error = _remove_sandbox(backup, sandbox)
            result.sandbox = str(sandbox) if result.cleanup_error else None
        hook = backup.on_success if result.ok else backup.on_failure
        if hook:
            _notify(hook, result)


def _notify(command: str, result: RunResult) -> None:
    """Run the on_failure or on_success hook with the result as JSON on stdin and summary vars in the env."""
    summary = result.error or "; ".join(f"{c.name}: {c.detail}" for c in result.checks if not c.ok)
    env = {
        **os.environ,
        "BACKUP_NAME": result.backup,
        "BACKUP_SUMMARY": summary[:500],
        "BACKUP_SNAPSHOT": result.snapshot_id or "",
    }
    try:
        run_group(["/bin/sh", "-c", command], input=json.dumps(result.to_dict()), env=env, timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        pass
