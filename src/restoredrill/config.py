"""Drill configuration: a TOML file with one table per drill.

Example::

    [drill.photos]
    source = "restic"
    repo = "/mnt/backup/restic"
    password_file = "~/keys/restic.pass"
    max_age_hours = 26

    [[drill.photos.checks]]
    type = "min_files"
    path = "srv/photos"
    count = 100
"""

from __future__ import annotations

import os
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


class ConfigError(ValueError):
    """Raised for an invalid drill file. The message names the drill and the key."""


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
class Drill:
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


PATH_KEYS = {"path", "repo", "password_file", "passphrase_file", "config_file", "manifest"}


def load(path: str | Path) -> list[Drill]:
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from None
    return parse(data, base=path.parent.resolve())


def parse(data: dict[str, Any], base: Path) -> list[Drill]:
    drills_raw = data.get("drill")
    if not isinstance(drills_raw, dict) or not drills_raw:
        raise ConfigError("no drills defined: add at least one [drill.<name>] table")
    defaults = data.get("defaults", {})
    drills = []
    for name, raw in drills_raw.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"drill.{name} must be a table")
        merged = {**defaults, **raw}
        drills.append(_parse_drill(name, merged, base))
    return drills


def _parse_drill(name: str, raw: dict[str, Any], base: Path) -> Drill:
    raw = dict(raw)
    source = raw.pop("source", None)
    if source not in SOURCES:
        raise ConfigError(f"drill.{name}: source must be one of {sorted(SOURCES)}, got {source!r}")
    for key in REQUIRED_SOURCE_KEYS[source]:
        if key not in raw:
            raise ConfigError(f"drill.{name}: source '{source}' needs '{key}'")

    sandbox = raw.pop("sandbox", "tempdir")
    if sandbox not in SANDBOXES:
        raise ConfigError(f"drill.{name}: sandbox must be one of {sorted(SANDBOXES)}")

    checks_raw = raw.pop("checks", [])
    checks = []
    for i, c in enumerate(checks_raw):
        c = dict(c)
        ctype = c.pop("type", None)
        if ctype not in CHECK_TYPES:
            raise ConfigError(f"drill.{name}.checks[{i}]: type must be one of {sorted(CHECK_TYPES)}")
        cname = c.pop("name", "")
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
            raise ConfigError(f"drill.{name}: {key} must be a number") from None

    drill = Drill(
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
    )
    if sandbox == "docker" and not drill.docker_image:
        raise ConfigError(f"drill.{name}: sandbox 'docker' needs docker_image")
    drill.options = {k: (expand(v, base) if k in PATH_KEYS else v) for k, v in raw.items()}
    return drill
