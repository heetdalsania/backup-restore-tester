"""Run a drill: restore into a throwaway sandbox, check freshness, run checks, record, clean up."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import backends
from .checks import CheckResult, run_check
from .config import Check, Drill


@dataclass
class DrillResult:
    drill: str
    ok: bool
    started: str
    seconds: float
    snapshot_id: str | None = None
    snapshot_time: str | None = None
    snapshot_age_hours: float | None = None
    restored_files: int = 0
    restored_bytes: int = 0
    error: str | None = None
    checks: list[CheckResult] = field(default_factory=list)
    sandbox: str | None = None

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


def _docker_check(drill: Drill, c: Check, root: Path) -> CheckResult:
    """Run a command check inside a container with the restored tree mounted read-write at /restore."""
    start = time.monotonic()
    binary = drill.opt("docker_binary", "docker")
    cmd = [
        binary, "run", "--rm", "--network", drill.opt("docker_network", "none"),
        "-v", f"{root}:/restore", "-w", "/restore", "-e", "RESTORE_ROOT=/restore",
        drill.docker_image, "/bin/sh", "-c", c.options["run"],
    ]
    timeout = int(c.options.get("timeout", 600))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return CheckResult(c.label(), False, f"{binary} not found", 0.0)
    except subprocess.TimeoutExpired:
        return CheckResult(c.label(), False, f"timed out after {timeout}s", float(timeout))
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    tail = lines[-1] if lines else ""
    ok = proc.returncode == 0
    expect = c.options.get("expect_output")
    if ok and expect is not None and expect not in proc.stdout:
        ok, tail = False, f"output did not contain {expect!r}"
    detail = f"exit {proc.returncode}" + (f": {tail}" if tail else "")
    return CheckResult(c.label(), ok, detail, round(time.monotonic() - start, 3))


def run_drill(drill: Drill, now: datetime | None = None) -> DrillResult:
    now = now or datetime.now(timezone.utc)
    t0 = time.monotonic()
    result = DrillResult(drill=drill.name, ok=False, started=now.isoformat(timespec="seconds"), seconds=0.0)

    if drill.sandbox_root:
        Path(drill.sandbox_root).mkdir(parents=True, exist_ok=True)
    sandbox = Path(tempfile.mkdtemp(prefix=f"restore-drill-{drill.name}-", dir=drill.sandbox_root))
    target = sandbox / "restore"
    target.mkdir()
    result.sandbox = str(sandbox)
    try:
        try:
            restored = backends.restore(drill, target)
        except backends.RestoreError as e:
            result.error = f"restore failed: {e}"
            return result
        except Exception as e:  # an unexpected failure is still a failed drill, never a crash
            result.error = f"restore failed: {type(e).__name__}: {e}"
            return result
        snap = restored.snapshot
        result.snapshot_id = snap.id
        if snap.time:
            result.snapshot_time = snap.time.isoformat(timespec="seconds")
            result.snapshot_age_hours = round((now - snap.time).total_seconds() / 3600, 2)
        result.restored_files, result.restored_bytes = _tree_size(restored.root)

        if result.restored_files == 0 and not drill.opt("allow_empty", False):
            result.error = "restore produced no files"
            return result

        if drill.max_age_hours is not None:
            if result.snapshot_age_hours is None:
                result.checks.append(CheckResult("freshness", False, "snapshot time unknown, cannot check max_age_hours"))
            else:
                fresh = result.snapshot_age_hours <= drill.max_age_hours
                result.checks.append(
                    CheckResult(
                        "freshness",
                        fresh,
                        f"newest snapshot is {result.snapshot_age_hours:.1f} h old (limit {drill.max_age_hours:g} h)",
                    )
                )

        for c in drill.checks:
            if drill.sandbox == "docker" and c.type == "command":
                result.checks.append(_docker_check(drill, c, restored.root))
            else:
                result.checks.append(run_check(c, restored.root))

        result.ok = all(c.ok for c in result.checks)
        return result
    finally:
        result.seconds = round(time.monotonic() - t0, 3)
        if drill.keep_sandbox or (not result.ok and drill.opt("keep_on_failure", False)):
            pass
        else:
            shutil.rmtree(sandbox, ignore_errors=True)
            result.sandbox = None
        if not result.ok and drill.on_failure:
            _notify(drill.on_failure, result)


def _notify(command: str, result: DrillResult) -> None:
    """Run the on_failure hook with the result as JSON on stdin and summary vars in the env."""
    summary = result.error or "; ".join(f"{c.name}: {c.detail}" for c in result.checks if not c.ok)
    env = {
        **os.environ,
        "DRILL_NAME": result.drill,
        "DRILL_SUMMARY": summary[:500],
        "DRILL_SNAPSHOT": result.snapshot_id or "",
    }
    try:
        subprocess.run(["/bin/sh", "-c", command], input=json.dumps(result.to_dict()), text=True, env=env, timeout=120, capture_output=True)
    except (subprocess.TimeoutExpired, OSError):
        pass
