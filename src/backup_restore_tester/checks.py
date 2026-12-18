"""Checks run against a restored tree. Each returns a CheckResult; none of them raise."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import Check
from .databases import check_database
from .proc import run_group


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    seconds: float = 0.0


def _within(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if not p.is_relative_to(root.resolve()):
        raise ValueError(f"path escapes the restore root: {rel}")
    return p


def _iter_files(p: Path):
    if p.is_file():
        yield p
        return
    for dirpath, _, files in os.walk(p):
        for f in files:
            yield Path(dirpath) / f


def check_file_exists(c: Check, root: Path) -> tuple[bool, str]:
    paths = c.options.get("paths") or [c.options["path"]]
    missing = [rel for rel in paths if not _within(root, rel).exists()]
    if missing:
        return False, "missing: " + ", ".join(missing[:10])
    return True, f"{len(paths)} path(s) present"


def check_min_files(c: Check, root: Path) -> tuple[bool, str]:
    p = _within(root, c.options.get("path", "."))
    if not p.exists():
        return False, f"{c.options.get('path', '.')} not found"
    n = sum(1 for _ in _iter_files(p))
    want = int(c.options["count"])
    return n >= want, f"{n} files (need ≥ {want})"


def check_min_bytes(c: Check, root: Path) -> tuple[bool, str]:
    p = _within(root, c.options.get("path", "."))
    if not p.exists():
        return False, f"{c.options.get('path', '.')} not found"
    total = sum(f.stat().st_size for f in _iter_files(p) if not f.is_symlink())
    want = int(c.options["bytes"])
    return total >= want, f"{_human(total)} (need ≥ {_human(want)})"


def check_manifest(c: Check, root: Path) -> tuple[bool, str]:
    """Compare files against a manifest written by `backup-restore-tester manifest` at backup time.

    The manifest is JSON: {"files": {"relative/path": "sha256hex", ...}}. `sample` limits how
    many entries are hashed (deterministic: sorted, evenly spaced) for large trees.
    """
    manifest = json.loads(Path(c.options["manifest"]).read_text(encoding="utf-8"))
    files: dict[str, str] = manifest["files"]
    prefix = c.options.get("path", "")
    items = sorted(files.items())
    sample = c.options.get("sample")
    if sample and len(items) > int(sample):
        step = len(items) / int(sample)
        items = [items[int(i * step)] for i in range(int(sample))]
    missing, changed = [], []
    for rel, digest in items:
        p = _within(root, os.path.join(prefix, rel))
        if not p.is_file():
            missing.append(rel)
        elif sha256_file(p) != digest:
            changed.append(rel)
    bad = len(missing) + len(changed)
    detail = f"{len(items) - bad}/{len(items)} files match"
    if missing:
        detail += f"; missing {len(missing)} (e.g. {missing[0]})"
    if changed:
        detail += f"; changed {len(changed)} (e.g. {changed[0]})"
    return bad == 0, detail


def check_sqlite(c: Check, root: Path) -> tuple[bool, str]:
    db = _within(root, c.options["path"])
    if not db.is_file():
        return False, f"{c.options['path']} not found"
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
        try:
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                return False, f"integrity_check: {integrity}"
            notes = ["integrity ok"]
            for table, minimum in (c.options.get("min_rows") or {}).items():
                if not table.replace("_", "").isalnum():
                    return False, f"bad table name {table!r}"
                n = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                if n < int(minimum):
                    return False, f"{table}: {n} rows (need ≥ {minimum})"
                notes.append(f"{table}={n}")
            if c.options.get("query"):
                row = con.execute(c.options["query"]).fetchone()
                value = row[0] if row else None
                expect = c.options.get("expect")
                if expect is not None and str(value) != str(expect):
                    return False, f"query returned {value!r}, expected {expect!r}"
                if expect is None and not value:
                    return False, f"query returned falsy {value!r}"
                notes.append(f"query={value!r}")
            return True, ", ".join(notes)
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        return False, f"not a readable database: {e}"


def check_command(c: Check, root: Path) -> tuple[bool, str]:
    """Run a shell command with the restore root as cwd and $RESTORE_ROOT set."""
    timeout = int(c.options.get("timeout", 600))
    try:
        proc = run_group(
            ["/bin/sh", "-c", c.options["run"]],
            cwd=root,
            timeout=timeout,
            env={**os.environ, "RESTORE_ROOT": str(root)},
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    out = (proc.stdout + proc.stderr).strip().splitlines()
    tail = out[-1] if out else ""
    expect = c.options.get("expect_output")
    if proc.returncode != 0:
        return False, f"exit {proc.returncode}: {tail}"
    if expect is not None and expect not in proc.stdout:
        return False, f"output did not contain {expect!r}"
    return True, f"exit 0{': ' + tail if tail else ''}"


def check_http(c: Check, root: Path) -> tuple[bool, str]:
    """Poll a URL until it answers with the expected status (for app containers started by a command check)."""
    url = c.options["url"]
    want = int(c.options.get("status", 200))
    contains = c.options.get("contains")
    deadline = time.monotonic() + float(c.options.get("wait_seconds", 30))
    last = "no response"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                body = r.read(1_000_000).decode("utf-8", "replace")
                status = r.status
        except urllib.error.HTTPError as e:
            status, body = e.code, ""
        except (urllib.error.URLError, OSError) as e:
            status, body, last = None, "", str(e)
        if status == want and (contains is None or contains in body):
            return True, f"HTTP {status}"
        if status is not None:
            last = f"HTTP {status}" + (f", body lacks {contains!r}" if status == want else "")
        if time.monotonic() >= deadline:
            return False, last
        time.sleep(1)


def check_newest_file(c: Check, root: Path) -> tuple[bool, str]:
    """Catches a backup job that runs every night but keeps saving the same old files."""
    p = _within(root, c.options.get("path", "."))
    if not p.exists():
        return False, f"{c.options.get('path', '.')} not found"
    newest = max((f for f in _iter_files(p) if not f.is_symlink()), key=lambda f: f.stat().st_mtime, default=None)
    if newest is None:
        return False, "no files"
    age = (time.time() - newest.stat().st_mtime) / 3600
    limit = float(c.options["max_age_hours"])
    if age < -1:
        return False, f"{newest.name} is dated {-age:.1f} h in the future"
    return age <= limit, f"{newest.name} was last changed {age:.1f} h ago (limit {limit:g} h)"


CHECKS = {
    "file_exists": check_file_exists,
    "min_files": check_min_files,
    "min_bytes": check_min_bytes,
    "manifest": check_manifest,
    "sqlite": check_sqlite,
    "command": check_command,
    "http": check_http,
    "newest_file": check_newest_file,
    "postgres": check_database,
    "mysql": check_database,
}


def run_check(c: Check, root: Path, docker_binary: str = "docker") -> CheckResult:
    start = time.monotonic()
    try:
        extra = {"binary": docker_binary} if c.type in ("postgres", "mysql") else {}
        ok, detail = CHECKS[c.type](c, root, **extra)
    except Exception as e:  # a broken check is a failed check, never a crash
        ok, detail = False, f"{type(e).__name__}: {e}"
    return CheckResult(c.label(), ok, detail, round(time.monotonic() - start, 3))


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(root: Path) -> dict:
    files = {}
    for f in sorted(_iter_files(root)):
        if f.is_symlink():
            continue
        files[f.relative_to(root).as_posix()] = sha256_file(f)
    return {"version": 1, "root": str(root), "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "files": files}


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"
