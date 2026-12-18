"""The static HTML status page: one self-contained file with no scripts and no external requests."""

from __future__ import annotations

import html
from datetime import datetime, timezone

from . import __version__

STRIP = 30  # runs shown in each backup's history strip

CSS = """
:root{color-scheme:light dark;--bg:#f6f7f5;--card:#fff;--ink:#1a211d;--muted:#5d6862;--line:#dfe4e0;--ok:#1d7a4c;--bad:#b3261e;--none:#8a948e;--none-bar:#d5dbd7}
@media (prefers-color-scheme:dark){:root{--bg:#121614;--card:#1a201d;--ink:#e7ece9;--muted:#9aa69f;--line:#2c3530;--ok:#4cc38a;--bad:#ff7b72;--none:#8a948e;--none-bar:#333d38}}
*{box-sizing:border-box}
body{font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink);background:var(--bg);margin:0}
main{max-width:1000px;margin:0 auto;padding:2.5rem 1.25rem 4rem}
h1{font-size:1.5rem;line-height:1.25;margin:0 0 .25rem;text-wrap:balance} h2{font-size:1.05rem;margin:2.5rem 0 .75rem}
.muted{color:var(--muted)} p{margin:.25rem 0;max-width:70ch}
.backups{list-style:none;margin:1.5rem 0 0;padding:0;background:var(--card);border:1px solid var(--line);border-radius:8px}
.backups li{padding:1rem 1.25rem;border-top:1px solid var(--line)} .backups li:first-child{border-top:0}
.row{display:flex;flex-wrap:wrap;gap:.25rem 1rem;align-items:baseline;justify-content:space-between}
.name{font-weight:600;overflow-wrap:anywhere} .state{font-weight:600}
.ok{color:var(--ok)} .bad{color:var(--bad)} .none{color:var(--none)}
.strip{display:flex;gap:3px;height:22px;margin:.6rem 0 .5rem} .strip i{flex:1;border-radius:2px;background:var(--none-bar)}
.strip i.ok{background:var(--ok)} .strip i.bad{background:var(--bad)}
.why{overflow-wrap:anywhere}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:8px}
table{border-collapse:collapse;width:100%;font-size:.9rem;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:.5rem .9rem;border-top:1px solid var(--line);vertical-align:top} tr:first-child th{border-top:0}
th{color:var(--muted);font-weight:500} td:nth-child(-n+3){white-space:nowrap}
"""


def _e(v) -> str:
    return html.escape("" if v is None else str(v))


def _when(iso: str | None) -> str:
    return iso[:16].replace("T", " ") if iso else "never"


def _age(hours: float | None) -> str:
    if hours is None:
        return "never proven"
    if hours < 1:
        return "less than 1 h ago"
    return f"{hours:.0f} h ago" if hours < 48 else f"{hours / 24:.0f} days ago"


def _took(seconds: float | None) -> str:
    """The measured restore time, the number to plan an outage around."""
    if seconds is None:
        return ""
    text = f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"
    return f"Restored in {'under 1 s' if seconds < 1 else text}, "


def _why(run: dict) -> str:
    return run.get("error") or "; ".join(f"{c['name']}: {c['detail']}" for c in run["checks"] if not c["ok"])


def _strip(runs: list[dict]) -> str:
    """The last runs, oldest first, padded on the left so every backup's strip has the same scale."""
    bars = ["<i></i>"] * (STRIP - len(runs))
    for r in reversed(runs):
        state = "ok" if r["ok"] else "bad"
        bars.append(f'<i class="{state}" title="{_e(_when(r["started"]))}: {"passed" if r["ok"] else "failed"}"></i>')
    passed = sum(1 for r in runs if r["ok"])
    return f'<div class="strip" role="img" aria-label="{passed} of the last {len(runs)} runs passed">{"".join(bars)}</div>'


def html_report(rows: list[dict], recent: list[dict], note: str = "") -> str:
    by_backup: dict[str, list[dict]] = {}
    for run in recent:
        by_backup.setdefault(run["backup"], []).append(run)

    failing = [r for r in rows if r["last_ok"] is False]
    unproven = [r for r in rows if r["last_ok"] is None]
    if failing:
        title = f"{len(failing)} of {len(rows)} backups failed {'its' if len(failing) == 1 else 'their'} last restore"
    elif unproven:
        title = f"{len(unproven)} of {len(rows)} backups {'has' if len(unproven) == 1 else 'have'} never been tested"
    else:
        title = "Every backup passed its last restore"

    items = []
    for r in rows:
        cls, state = ("none", "Not run yet") if r["last_ok"] is None else (("ok", "Restores") if r["last_ok"] else ("bad", "Failing"))
        streak = f", {r['failing_streak']} in a row" if r["failing_streak"] > 1 else ""
        runs = by_backup.get(r["backup"], [])[:STRIP]
        why = (_why(runs[0]) if runs and not runs[0]["ok"] else "") or r["last_error"]
        items.append(
            f'<li><div class="row"><span class="name">{_e(r["backup"])}</span><span class="state {cls}">{state}{streak}</span></div>'
            f'{_strip(runs)}<div class="row muted"><span>Last proven restore: {_e(_when(r["last_proven"]))}'
            f'{" UTC" if r["last_proven"] else ""}</span><span>{_took(r.get("restore_seconds"))}{_age(r["proven_age_hours"])}</span></div>'
            + (f'<p class="why {cls}">{_e(why)}</p>' if why else "") + "</li>")

    table = []
    for run in recent[:50]:
        cls = "ok" if run["ok"] else "bad"
        table.append(f'<tr><td>{_e(_when(run["started"]))}</td><td>{_e(run["backup"])}</td><td class="{cls}">{"pass" if run["ok"] else "FAIL"}</td>'
                     f'<td>{_e((run["snapshot_id"] or "")[:24])}</td><td class="why">{_e("" if run["ok"] else _why(run))}</td></tr>')
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Restore tests</title><style>{CSS}</style></head><body><main>
<h1>{title}</h1>
<p class="muted">{_e(note + " " if note else "")}Generated {generated} UTC. A backup counts as proven only when a test restored it and every check passed. Bars show the last {STRIP} runs, newest on the right.</p>
<ul class="backups">{"".join(items)}</ul>
<h2>Recent runs</h2>
<div class="scroll"><table><tr><th>Started (UTC)</th><th>Backup</th><th>Result</th><th>Snapshot</th><th>What failed</th></tr>{"".join(table)}</table></div>
<p class="muted" style="margin-top:2rem">backup-restore-tester {__version__}</p>
</main></body></html>
"""
