"""Restore backends. Each one finds the snapshot to test and restores it into a target directory.

No backend writes to the backup source. Restic, Borg and Kopia are driven through their own
CLIs, which must be on PATH (or named with the `binary` option).
"""

from __future__ import annotations

import glob
import json
import lzma
import os
import shutil
import sqlite3
import subprocess
import tarfile
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Backup
from .proc import run_group


class RestoreError(RuntimeError):
    pass


@dataclass
class Snapshot:
    id: str
    time: datetime | None
    description: str = ""


@dataclass
class RestoreResult:
    snapshot: Snapshot
    root: Path  # directory the checks run against


def _mtime(p: Path) -> datetime:
    return datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)


def parse_time(value: str, *, naive_is_local: bool = False) -> datetime:
    """Parse the ISO-8601 variants restic, borg and kopia emit (nanoseconds, Z, offsets).

    A time without an offset is read as UTC, or as this machine's local time when naive_is_local."""
    v = value.strip().replace("Z", "+00:00")
    # Trim fractional seconds beyond microseconds: 2024-01-01T10:00:00.123456789+00:00
    if "." in v:
        head, rest = v.split(".", 1)
        digits = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            digits += rest[i]
            i += 1
        v = f"{head}.{digits[:6].ljust(6, '0')}{rest[i:]}"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.astimezone() if naive_is_local else dt.replace(tzinfo=timezone.utc)
    return dt


class Space:
    """Keeps a restore from filling the disk it lands on."""

    def __init__(self, backup: Backup, target: Path):
        self.target, self.floor = target, backup.min_free_gb * 1e9

    def check(self, need: int = 0) -> None:
        free = shutil.disk_usage(self.target).free
        if free - need < self.floor:
            what = f"this restore needs {need / 1e9:.1f} GB and " if need else ""
            raise RestoreError(f"not enough disk space: {what}{free / 1e9:.1f} GB is free in {self.target.parent.parent}, and min_free_gb "
                               f"keeps {self.floor / 1e9:g} GB unused (set sandbox_root to a larger disk, or use include)")


def run(cmd: list[str], *, timeout: int, env: dict | None = None, cwd: str | Path | None = None, space: Space | None = None) -> str:
    try:
        proc = run_group(cmd, timeout=timeout, env={**os.environ, **(env or {})}, cwd=cwd, watch=space.check if space else None)
    except FileNotFoundError:
        raise RestoreError(f"command not found: {cmd[0]} (install it or set the 'binary' option)") from None
    except subprocess.TimeoutExpired:
        raise RestoreError(f"timed out after {timeout}s: {' '.join(cmd[:3])} ...") from None
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise RestoreError(f"{cmd[0]} exited {proc.returncode}: " + " | ".join(tail))
    return proc.stdout


def _newest(paths: list[Path]) -> Path:
    if not paths:
        raise RestoreError("no backup found at the configured path")
    return max(paths, key=lambda p: p.stat().st_mtime)


# --- file-based sources -------------------------------------------------------------------


def restore_dir(backup: Backup, target: Path) -> RestoreResult:
    src = Path(backup.opt("path"))
    if not src.is_dir():
        raise RestoreError(f"directory not found: {src}")
    if backup.opt("latest_child", False):
        children = [c for c in src.iterdir() if c.is_dir() and not c.name.startswith(".")]
        src = _newest(children)
    Space(backup, target).check(sum(f.lstat().st_size for f in src.rglob("*") if f.is_file()))
    shutil.copytree(src, target, dirs_exist_ok=True, symlinks=True)
    return RestoreResult(Snapshot(id=src.name, time=_mtime(src), description=str(src)), target)


def _pick_archive(backup: Backup) -> Path:
    pattern = backup.opt("path")
    if Path(pattern).is_file():  # an exact name wins, even one containing [ or ?
        return Path(pattern)
    matches = [Path(p) for p in glob.glob(pattern)]
    matches = [m for m in matches if m.is_file()]
    return _newest(matches)


def _tar_filter(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """Python's 'data' filter (no absolute paths, no '..' escapes), relaxed for what real backups contain.

    Sockets, pipes and devices hold no data, so they are skipped. A symlink to somewhere outside the sandbox,
    such as /etc/localtime, is recreated but never followed: 'tar_filter' still refuses any member whose
    real destination is outside, including one reached through such a link."""
    if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
        return None
    try:
        return tarfile.data_filter(member, dest)
    except (tarfile.AbsoluteLinkError, tarfile.LinkOutsideDestinationError):
        if not member.issym():
            raise
        return tarfile.tar_filter(member, dest)


def restore_tar(backup: Backup, target: Path) -> RestoreResult:
    archive = _pick_archive(backup)
    space = Space(backup, target)

    def checked(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
        space.check(member.size)  # a compressed archive does not say how large it is until it is read
        return _tar_filter(member, dest)

    try:
        with tarfile.open(archive) as tf:
            tf.extractall(target, filter=checked)
    except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError) as e:
        # EOFError is what a truncated .tar.gz raises; zlib/lzma errors mean corrupted compression.
        raise RestoreError(f"could not extract {archive.name}: {type(e).__name__}: {e}") from None
    return RestoreResult(Snapshot(id=archive.name, time=_mtime(archive), description=str(archive)), target)


def restore_zip(backup: Backup, target: Path) -> RestoreResult:
    archive = _pick_archive(backup)
    try:
        with zipfile.ZipFile(archive) as zf:
            bad = zf.testzip()
            if bad:
                raise RestoreError(f"CRC error in {archive.name}: {bad}")
            root = target.resolve()
            for member in zf.namelist():
                dest = (target / member).resolve()
                if not dest.is_relative_to(root):
                    raise RestoreError(f"unsafe path in {archive.name}: {member}")
            Space(backup, target).check(sum(i.file_size for i in zf.infolist()))
            zf.extractall(target)
            for info in zf.infolist():  # zipfile does not restore times, and newest_file depends on them
                try:
                    when = datetime(*info.date_time).timestamp()
                    os.utime(target / info.filename, (when, when))
                except (ValueError, OSError, OverflowError):
                    pass
    except zipfile.BadZipFile as e:
        raise RestoreError(f"could not open {archive.name}: {e}") from None
    return RestoreResult(Snapshot(id=archive.name, time=_mtime(archive), description=str(archive)), target)


def restore_sqlite(backup: Backup, target: Path) -> RestoreResult:
    db = _pick_archive(backup)
    dest = target / db.name
    target.mkdir(parents=True, exist_ok=True)
    Space(backup, target).check(db.stat().st_size)
    # Use SQLite's backup API so a database captured mid-write is copied consistently.
    try:
        src = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        out = sqlite3.connect(dest)
        with out:
            src.backup(out)
        src.close()
        out.close()
    except sqlite3.DatabaseError as e:
        raise RestoreError(f"{db.name} is not a readable SQLite database: {e}") from None
    return RestoreResult(Snapshot(id=db.name, time=_mtime(db), description=str(db)), target)


# --- tool-based sources -------------------------------------------------------------------


def _choose(snapshots: list[Snapshot], wanted: str) -> Snapshot:
    if not snapshots:
        raise RestoreError("the repository has no snapshots")
    if wanted == "latest":
        dated = [s for s in snapshots if s.time]
        return max(dated, key=lambda s: s.time) if dated else snapshots[-1]
    for s in snapshots:
        if s.id == wanted or s.id.startswith(wanted):
            return s
    raise RestoreError(f"snapshot {wanted!r} not found")


def restore_restic(backup: Backup, target: Path) -> RestoreResult:
    binary = backup.opt("binary", "restic")
    # Restic writes a lock file to the repository even for reading. Without it a test never writes there, works on a
    # read-only repository and cannot leave a stale lock that blocks the next prune.
    base = [binary, "--no-lock", "-r", backup.opt("repo")]
    if backup.opt("password_file"):
        base += ["--password-file", backup.opt("password_file")]
    listing = base + ["snapshots", "--json"]
    for host in _as_list(backup.opt("host")):
        listing += ["--host", host]
    for tag in _as_list(backup.opt("tag")):
        listing += ["--tag", tag]
    raw = json.loads(run(listing, timeout=backup.timeout_seconds) or "[]")
    snaps = [
        Snapshot(id=s.get("id") or s.get("short_id"), time=parse_time(s["time"]), description=", ".join(s.get("paths", [])))
        for s in raw
    ]
    snap = _choose(snaps, backup.opt("snapshot", "latest"))
    cmd = base + ["restore", snap.id, "--target", str(target)]
    for inc in _as_list(backup.opt("include")):
        cmd += ["--include", inc]
    run(cmd, timeout=backup.timeout_seconds, space=Space(backup, target))
    return RestoreResult(snap, target)


def restore_borg(backup: Backup, target: Path) -> RestoreResult:
    binary = backup.opt("binary", "borg")
    env = {}
    if backup.opt("passphrase_file"):
        env["BORG_PASSCOMMAND"] = f"cat {_shell_quote(backup.opt('passphrase_file'))}"
    repo = backup.opt("repo")
    raw = json.loads(run([binary, "list", "--json", repo], timeout=backup.timeout_seconds, env=env))
    snaps = [
        Snapshot(id=a["name"], description=a.get("id", ""),
                 # borg 1.x prints local time without an offset
                 time=parse_time(a.get("time") or a.get("start"), naive_is_local=True))
        for a in raw.get("archives", [])
    ]
    snap = _choose(snaps, backup.opt("snapshot", "latest"))
    target.mkdir(parents=True, exist_ok=True)
    cmd = [binary, "extract", f"{repo}::{snap.id}"] + _as_list(backup.opt("include"))
    run(cmd, timeout=backup.timeout_seconds, env=env, cwd=target, space=Space(backup, target))
    return RestoreResult(snap, target)


def restore_kopia(backup: Backup, target: Path) -> RestoreResult:
    binary = backup.opt("binary", "kopia")
    common = []
    if backup.opt("config_file"):
        common += ["--config-file", backup.opt("config_file")]
    env = {}
    if backup.opt("password_file"):
        env["KOPIA_PASSWORD"] = Path(backup.opt("password_file")).read_text(encoding="utf-8").strip()
    listing = [binary, "snapshot", "list", "--json"] + common
    if backup.opt("snapshot_source"):
        listing.append(backup.opt("snapshot_source"))
    raw = json.loads(run(listing, timeout=backup.timeout_seconds, env=env) or "[]")
    snaps = [
        Snapshot(id=s["id"], time=parse_time(s["startTime"]), description=s.get("source", {}).get("path", ""))
        for s in raw
    ]
    snap = _choose(snaps, backup.opt("snapshot", "latest"))
    run([binary, "snapshot", "restore", snap.id, str(target)] + common, timeout=backup.timeout_seconds, env=env, space=Space(backup, target))
    return RestoreResult(snap, target)


def restore_command(backup: Backup, target: Path) -> RestoreResult:
    """Anything else: a shell command that restores into {target}.

    Optional `snapshot_time_command` prints the snapshot's ISO-8601 time, which enables the
    freshness check.
    """
    target.mkdir(parents=True, exist_ok=True)
    cmd = backup.opt("restore_command").replace("{target}", _shell_quote(str(target)))
    run(["/bin/sh", "-c", cmd], timeout=backup.timeout_seconds, space=Space(backup, target))
    when = None
    if backup.opt("snapshot_time_command"):
        out = run(["/bin/sh", "-c", backup.opt("snapshot_time_command")], timeout=120).strip()
        if out:
            when = parse_time(out.splitlines()[-1])
    return RestoreResult(Snapshot(id="command", time=when, description=backup.opt("restore_command")), target)


BACKENDS = {
    "dir": restore_dir,
    "tar": restore_tar,
    "zip": restore_zip,
    "sqlite": restore_sqlite,
    "restic": restore_restic,
    "borg": restore_borg,
    "kopia": restore_kopia,
    "command": restore_command,
}


def restore(backup: Backup, target: Path) -> RestoreResult:
    target.mkdir(parents=True, exist_ok=True)
    Space(backup, target).check()
    return BACKENDS[backup.source](backup, target)


def _as_list(v) -> list[str]:
    if v is None:
        return []
    return [v] if isinstance(v, str) else list(v)


def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"
