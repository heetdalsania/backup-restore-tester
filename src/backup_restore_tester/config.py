"""Backup configuration: a TOML file with one table per backup.

Example::

    [backup.photos]
    source = "restic"
    repo = "/mnt/backup/restic"
    password_file = "~/keys/restic.pass"
    max_age_hours = 26

    [[backup.photos.checks]]
    type = "min_files"
    path = "srv/photos"
    count = 100
"""

from __future__ import annotations

import difflib
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SOURCES = {"dir", "tar", "zip", "sqlite", "restic", "borg", "kopia", "command"}
SANDBOXES = {"tempdir", "docker"}
CHECK_TYPES = {
    "file_exists",
    "min_files",
    "min_bytes",
    "manifest",
    "sqlite",
    "command",
    "http",
    "newest_file",
    "postgres",
    "mysql",
}

# Keys each source needs. Everything else in the table is passed through to the backend.
REQUIRED_SOURCE_KEYS = {
    "dir": ["path"],
    "tar": ["path"],
    "zip": ["path"],
    "sqlite": ["path"],
    "restic": ["repo"],
    "borg": ["repo"],
    "kopia": [],
    "command": ["restore_command"],
}


# Optional keys. An unknown key is an error: a misspelt "max_age_hours" must not quietly drop that check.
OPTIONAL_SOURCE_KEYS = {
    "dir": {"latest_child"},
    "tar": set(),
    "zip": set(),
    "sqlite": set(),
    "restic": {"binary", "password_file", "host", "tag", "include", "snapshot"},
    "borg": {"binary", "passphrase_file", "include", "snapshot"},
    "kopia": {"binary", "password_file", "config_file", "snapshot_source", "snapshot"},
    "command": {"snapshot_time_command"},
}
BACKUP_KEYS = {
    "source", "checks", "sandbox", "sandbox_root", "keep_sandbox", "keep_on_failure", "allow_empty", "max_age_hours",
    "timeout_seconds", "on_failure", "on_success", "min_free_gb", "docker_image", "docker_user", "docker_binary", "docker_network",
}
BOOL_KEYS = {"keep_sandbox", "keep_on_failure", "allow_empty", "latest_child"}
# type: (required, optional). Every check also takes "type" and "name".
CHECK_KEYS = {
    "file_exists": (set(), {"path", "paths"}),
    "min_files": ({"count"}, {"path"}),
    "min_bytes": ({"bytes"}, {"path"}),
    "manifest": ({"manifest"}, {"path", "sample"}),
    "sqlite": ({"path"}, {"min_rows", "query", "expect"}),
    "command": ({"run"}, {"expect_output", "timeout"}),
    "http": ({"url"}, {"status", "contains", "wait_seconds"}),
    "newest_file": ({"max_age_hours"}, {"path"}),
    "postgres": ({"path"}, {"image", "database", "min_rows", "query", "expect", "timeout"}),
    "mysql": ({"path"}, {"image", "database", "min_rows", "query", "expect", "timeout"}),
}
# table or schema.table
TABLE = re.compile(r"^[^\W\d][\w$-]*(\.[^\W\d][\w$-]*)?$")
INT_CHECK_KEYS = {"count", "bytes", "sample", "timeout", "status"}


class ConfigError(ValueError):
    """Raised for an invalid config file. The message names the backup and the key."""


@dataclass
class Check:
    type: str
    options: dict[str, Any]
    name: str = ""

    def label(self) -> str:
        if self.name:
            return self.name
        target = self.options.get("path") or self.options.get("url") or self.options.get("run") or ""
        return f"{self.type} {target}".strip()


@dataclass
class Backup:
    name: str
    source: str
    options: dict[str, Any]
    checks: list[Check] = field(default_factory=list)
    sandbox: str = "tempdir"
    sandbox_root: str | None = None
    keep_sandbox: bool = False
    max_age_hours: float | None = None
    timeout_seconds: int = 3600
    docker_image: str | None = None
    on_failure: str | None = None
    on_success: str | None = None
    min_free_gb: float = 1.0

    def opt(self, key: str, default: Any = None) -> Any:
        return self.options.get(key, default)


def expand(value: Any, base: Path) -> Any:
    """Expand ~ and $VARS in a path-like string and resolve it relative to the config file."""
    if not isinstance(value, str):
        return value
    expanded = os.path.expandvars(os.path.expanduser(value))
    p = Path(expanded)
    if not p.is_absolute():
        p = base / p
    return str(p)


# ssh://host/path, sftp:user@host:/path, s3:..., rest:https://..., user@host:/path
REMOTE_REPO = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*:|[^/\s]+@[^/\s:]+:)")


def expand_repo(value: Any, base: Path) -> Any:
    """Like expand, but a remote repository address is not a path and is passed on untouched."""
    if isinstance(value, str) and REMOTE_REPO.match(value):
        return os.path.expandvars(value)
    return expand(value, base)


def _reject_unknown(where: str, keys, known: set[str]) -> None:
    unknown = sorted(set(keys) - known)
    if unknown:
        near = difflib.get_close_matches(unknown[0], sorted(known), n=1)
        hint = f" (did you mean {near[0]!r}?)" if near else ""
        raise ConfigError(f"{where}: unknown key {unknown[0]!r}{hint}")


PATH_KEYS = {"path", "password_file", "passphrase_file", "config_file", "manifest"}


def load(path: str | Path) -> list[Backup]:
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from None
    return parse(data, base=path.parent.resolve())


def parse(data: dict[str, Any], base: Path) -> list[Backup]:
    backups_raw = data.get("backup")
    if not isinstance(backups_raw, dict) or not backups_raw:
        raise ConfigError("no backups defined: add at least one [backup.<name>] table")
    _reject_unknown("config file", data, {"backup", "defaults"})
    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ConfigError("defaults must be a table")
    any_source = BACKUP_KEYS.union(*OPTIONAL_SOURCE_KEYS.values(), *map(set, REQUIRED_SOURCE_KEYS.values()))
    _reject_unknown("defaults", defaults, any_source)
    backups = []
    for name, raw in backups_raw.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"backup.{name} must be a table")
        source = raw.get("source", defaults.get("source"))
        if source in SOURCES:
            known = BACKUP_KEYS | OPTIONAL_SOURCE_KEYS[source] | set(REQUIRED_SOURCE_KEYS[source])
            _reject_unknown(f"backup.{name}", raw, known)
        merged = {**defaults, **raw}
        backups.append(_parse_backup(name, merged, base))
    return backups


def _parse_backup(name: str, raw: dict[str, Any], base: Path) -> Backup:
    raw = dict(raw)
    source = raw.pop("source", None)
    if source not in SOURCES:
        raise ConfigError(f"backup.{name}: source must be one of {sorted(SOURCES)}, got {source!r}")
    for key in REQUIRED_SOURCE_KEYS[source]:
        if key not in raw:
            raise ConfigError(f"backup.{name}: source '{source}' needs '{key}'")

    sandbox = raw.pop("sandbox", "tempdir")
    if sandbox not in SANDBOXES:
        raise ConfigError(f"backup.{name}: sandbox must be one of {sorted(SANDBOXES)}")

    for key in BOOL_KEYS & raw.keys():
        if not isinstance(raw[key], bool):
            raise ConfigError(f"backup.{name}: {key} must be true or false")

    checks_raw = raw.pop("checks", [])
    if not isinstance(checks_raw, list) or not all(isinstance(c, dict) for c in checks_raw):
        raise ConfigError(f"backup.{name}: write each check as a [[backup.{name}.checks]] table")
    checks = []
    for i, c in enumerate(checks_raw):
        c = dict(c)
        ctype = c.pop("type", None)
        if ctype not in CHECK_TYPES:
            raise ConfigError(f"backup.{name}.checks[{i}]: type must be one of {sorted(CHECK_TYPES)}")
        cname = c.pop("name", "")
        where = f"backup.{name}.checks[{i}] ({ctype})"
        required, optional = CHECK_KEYS[ctype]
        _reject_unknown(where, c, required | optional)
        for key in sorted(required - c.keys()):
            raise ConfigError(f"{where}: needs {key!r}")
        if ctype == "file_exists" and not (c.get("path") or c.get("paths")):
            raise ConfigError(f"{where}: needs 'path' or 'paths'")
        for key in INT_CHECK_KEYS & c.keys():
            if not isinstance(c[key], int) or isinstance(c[key], bool) or c[key] < 0:
                raise ConfigError(f"{where}: {key} must be a whole number")
        rows = c.get("min_rows", {})
        if not isinstance(rows, dict) or not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in rows.values()):
            raise ConfigError(f"{where}: min_rows must look like {{ table = 100 }}")
        if ctype in ("postgres", "mysql"):
            for table in rows:
                if not TABLE.match(table):
                    raise ConfigError(f"{where}: {table!r} is not a table name (use table or schema.table)")
        if ctype == "newest_file":
            if isinstance(c["max_age_hours"], bool) or not isinstance(c["max_age_hours"], int | float) or c["max_age_hours"] <= 0:
                raise ConfigError(f"{where}: max_age_hours must be a number above 0")
            if source == "sqlite":
                raise ConfigError(f"{where}: a sqlite source is copied as a new file; use max_age_hours on the backup instead")
        if "manifest" in c:
            c["manifest"] = expand(c["manifest"], base)
        checks.append(Check(type=ctype, options=c, name=cname))

    def pop_num(key: str, cast, default=None):
        v = raw.pop(key, default)
        if v is None:
            return None
        try:
            return cast(v)
        except (TypeError, ValueError):
            raise ConfigError(f"backup.{name}: {key} must be a number") from None

    backup = Backup(
        name=name,
        source=source,
        options={},
        checks=checks,
        sandbox=sandbox,
        sandbox_root=expand(raw.pop("sandbox_root"), base) if "sandbox_root" in raw else None,
        keep_sandbox=bool(raw.pop("keep_sandbox", False)),
        max_age_hours=pop_num("max_age_hours", float),
        timeout_seconds=pop_num("timeout_seconds", int, 3600),
        docker_image=raw.pop("docker_image", None),
        on_failure=raw.pop("on_failure", None),
        on_success=raw.pop("on_success", None),
        min_free_gb=pop_num("min_free_gb", float, 1.0),
    )
    if sandbox == "docker" and not backup.docker_image:
        raise ConfigError(f"backup.{name}: sandbox 'docker' needs docker_image")
    backup.options = {k: (expand_repo(v, base) if k == "repo" else expand(v, base) if k in PATH_KEYS else v) for k, v in raw.items()}
    return backup
