"""Drill history in a local SQLite file, plus the text and metrics built from it."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .runner import DrillResult
from .term import paint

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    drill TEXT NOT NULL,
    started TEXT NOT NULL,
    ok INTEGER NOT NULL,
    seconds REAL,
    snapshot_id TEXT,
    snapshot_time TEXT,
    error TEXT,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_drill ON runs(drill, started);
"""


class History:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.path)
        self.con.executescript(SCHEMA)

    def close(self) -> None:
        self.con.close()

    def record(self, r: DrillResult) -> None:
        with self.con:
            self.con.execute(
                "INSERT INTO runs (drill, started, ok, seconds, snapshot_id, snapshot_time, error, result_json)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (r.drill, r.started, int(r.ok), r.seconds, r.snapshot_id, r.snapshot_time, r.error, json.dumps(r.to_dict())),
            )

    def runs(self, drill: str | None = None, limit: int = 50) -> list[dict]:
        q = "SELECT result_json FROM runs"
        args: tuple = ()
        if drill:
            q += " WHERE drill = ?"
            args = (drill,)
        q += " ORDER BY started DESC, id DESC LIMIT ?"
        return [json.loads(row[0]) for row in self.con.execute(q, args + (limit,))]

    def status(self, drills: list[str], now: datetime | None = None) -> list[dict]:
        """Per drill: the last run, and the last *proven* restore (latest passing run)."""
        now = now or datetime.now(timezone.utc)
        out = []
        for name in drills:
            last = self.con.execute(
                "SELECT started, ok, error, snapshot_id FROM runs WHERE drill=? ORDER BY started DESC, id DESC LIMIT 1", (name,)
            ).fetchone()
            good = self.con.execute(
                "SELECT started, snapshot_id, result_json FROM runs WHERE drill=? AND ok=1 ORDER BY started DESC, id DESC LIMIT 1",
                (name,),
            ).fetchone()
            streak = 0
            for (ok,) in self.con.execute("SELECT ok FROM runs WHERE drill=? ORDER BY started DESC, id DESC", (name,)):
                if ok:
                    break
                streak += 1
            row = {
                "drill": name,
                "last_run": last[0] if last else None,
                "last_ok": bool(last[1]) if last else None,
                "last_error": last[2] if last else None,
                "last_proven": good[0] if good else None,
                "last_proven_snapshot": good[1] if good else None,
                "proven_age_hours": None,
                "failing_streak": streak,
                "restore_seconds": json.loads(good[2]).get("restore_seconds") if good else None,
            }
            if good:
                row["proven_age_hours"] = round((now - datetime.fromisoformat(good[0])).total_seconds() / 3600, 1)
            out.append(row)
        return out


def format_result(r: DrillResult, colour: bool = False) -> str:
    mark = paint("[PASS]", "green", colour) if r.ok else paint("[FAIL]", "red", colour)
    lines = [f"{mark} {r.drill}  ({r.seconds:.1f}s)"]
    if r.snapshot_id:
        age = f", {r.snapshot_age_hours:.1f} h old" if r.snapshot_age_hours is not None else ""
        lines.append(f"  snapshot {_short(r.snapshot_id)}{age}: restored {r.restored_files} files, {_human(r.restored_bytes)}"
                     + (f" in {r.restore_seconds:.1f} s" if r.restore_seconds is not None else ""))
    if r.error:
        lines.append(f"  error: {r.error}")
    for c in r.checks:
        tick = paint("✓", "green", colour) if c.ok else paint("✗", "red", colour)
        lines.append(f"  {tick} {c.name}: {c.detail}")
    if r.sandbox:
        lines.append(f"  sandbox kept at {r.sandbox}")
    if r.cleanup_error:
        lines.append(f"  warning: {r.cleanup_error}")
    return "\n".join(lines)


def format_status(rows: list[dict]) -> str:
    if not rows:
        return "no drills configured"
    out = [f"{'DRILL':<20} {'LAST RUN':<26} {'RESULT':<7} {'LAST PROVEN RESTORE':<26} AGE"]
    for r in rows:
        result = "-" if r["last_ok"] is None else ("pass" if r["last_ok"] else f"FAIL×{r['failing_streak']}")
        age = "never" if r["proven_age_hours"] is None else f"{r['proven_age_hours']:.0f} h"
        out.append(f"{r['drill']:<20} {r['last_run'] or 'never':<26} {result:<7} {r['last_proven'] or 'never':<26} {age}")
    return "\n".join(out)


def _label(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def prometheus(rows: list[dict]) -> str:
    """Metrics in node_exporter textfile-collector format."""
    out = [
        "# HELP restore_drill_last_success_timestamp_seconds Unix time of the last drill that passed.",
        "# TYPE restore_drill_last_success_timestamp_seconds gauge",
    ]
    for r in rows:
        if r["last_proven"]:
            ts = datetime.fromisoformat(r["last_proven"]).timestamp()
            out.append(f'restore_drill_last_success_timestamp_seconds{{drill="{_label(r["drill"])}"}} {ts:.0f}')
    out += [
        "# HELP restore_drill_last_run_ok 1 if the most recent drill passed, 0 if it failed.",
        "# TYPE restore_drill_last_run_ok gauge",
    ]
    for r in rows:
        if r["last_ok"] is not None:
            out.append(f'restore_drill_last_run_ok{{drill="{_label(r["drill"])}"}} {int(r["last_ok"])}')
    out += [
        "# HELP restore_drill_failing_streak Consecutive failed drills.",
        "# TYPE restore_drill_failing_streak gauge",
    ]
    for r in rows:
        out.append(f'restore_drill_failing_streak{{drill="{_label(r["drill"])}"}} {r["failing_streak"]}')
    timed = [r for r in rows if r.get("restore_seconds") is not None]
    if timed:
        out += [
            "# HELP restore_drill_restore_seconds How long the last proven restore took.",
            "# TYPE restore_drill_restore_seconds gauge",
        ]
    for r in timed:
        out.append(f'restore_drill_restore_seconds{{drill="{_label(r["drill"])}"}} {r["restore_seconds"]}')
    return "\n".join(out) + "\n"


def _short(snapshot: str) -> str:
    """Restic prints 64-digit IDs; the first 8 are how people refer to them."""
    return snapshot[:8] if len(snapshot) == 64 and snapshot.isalnum() else snapshot


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"
