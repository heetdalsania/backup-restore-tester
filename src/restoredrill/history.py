"""Drill history in a local SQLite file, plus the reports built from it."""

from __future__ import annotations

import html
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .runner import DrillResult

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
                "SELECT started, snapshot_id, snapshot_time FROM runs WHERE drill=? AND ok=1 ORDER BY started DESC, id DESC LIMIT 1",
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
            }
            if good:
                row["proven_age_hours"] = round((now - datetime.fromisoformat(good[0])).total_seconds() / 3600, 1)
            out.append(row)
        return out


def format_result(r: DrillResult) -> str:
    mark = "PASS" if r.ok else "FAIL"
    lines = [f"[{mark}] {r.drill}  ({r.seconds:.1f}s)"]
    if r.snapshot_id:
        age = f", {r.snapshot_age_hours:.1f} h old" if r.snapshot_age_hours is not None else ""
        lines.append(f"  snapshot {r.snapshot_id}{age}: restored {r.restored_files} files, {_human(r.restored_bytes)}")
    if r.error:
        lines.append(f"  error: {r.error}")
    for c in r.checks:
        lines.append(f"  {'✓' if c.ok else '✗'} {c.name}: {c.detail}")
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
    return "\n".join(out) + "\n"


def html_report(rows: list[dict], recent: list[dict]) -> str:
    def cell(v):
        return html.escape("" if v is None else str(v))

    body = []
    for r in rows:
        cls = "none" if r["last_ok"] is None else ("ok" if r["last_ok"] else "bad")
        age = "never" if r["proven_age_hours"] is None else f"{r['proven_age_hours']:.0f} h ago"
        body.append(
            f"<tr class={cls}><td>{cell(r['drill'])}</td><td>{cell(r['last_run'])}</td>"
            f"<td>{'—' if r['last_ok'] is None else ('pass' if r['last_ok'] else 'FAIL')}</td>"
            f"<td>{cell(r['last_proven'])}</td><td>{age}</td><td>{cell(r['last_error'])}</td></tr>"
        )
    runs = []
    for run in recent:
        failed = "; ".join(f"{c['name']}: {c['detail']}" for c in run["checks"] if not c["ok"]) or run.get("error") or ""
        runs.append(
            f"<tr class={'ok' if run['ok'] else 'bad'}><td>{cell(run['started'])}</td><td>{cell(run['drill'])}</td>"
            f"<td>{'pass' if run['ok'] else 'FAIL'}</td><td>{cell(run['snapshot_id'])}</td><td>{cell(failed)}</td></tr>"
        )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Restore drills</title>
<style>
body{{font:14px/1.45 system-ui,sans-serif;margin:2rem;color:#1d1d1f}}
table{{border-collapse:collapse;width:100%;margin-bottom:2rem}}
th,td{{text-align:left;padding:.4rem .6rem;border-bottom:1px solid #ddd;vertical-align:top}}
tr.ok td:nth-child(3){{color:#16794c}} tr.bad td:nth-child(3){{color:#b42318;font-weight:600}}
h1{{font-size:1.3rem}} h2{{font-size:1.05rem;margin-top:2rem}}
</style></head><body>
<h1>Restore drills</h1>
<p>Generated {datetime.now(timezone.utc).isoformat(timespec="seconds")}. A backup counts as proven only when a drill restored it and every check passed.</p>
<table><tr><th>Drill</th><th>Last run</th><th>Result</th><th>Last proven restore</th><th>Age</th><th>Last error</th></tr>
{''.join(body)}</table>
<h2>Recent runs</h2>
<table><tr><th>Started</th><th>Drill</th><th>Result</th><th>Snapshot</th><th>What failed</th></tr>
{''.join(runs)}</table>
</body></html>
"""


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"
