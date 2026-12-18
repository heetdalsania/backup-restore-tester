"""backup-restore-tester command line.

  backup-restore-tester demo [-o report.html]              try it on three made-up backups, two of them broken
  backup-restore-tester init [FILE]                        write a commented config file to edit
  backup-restore-tester run [-c backups.toml] [BACKUP ...]    restore and check; exit 1 if any backup fails
  backup-restore-tester status [-c backups.toml]            last run and last proven restore per backup
  backup-restore-tester history [-c backups.toml] [BACKUP]   recent runs
  backup-restore-tester report [-c backups.toml] -o FILE    static HTML status page
  backup-restore-tester metrics [-c backups.toml] [-o FILE] Prometheus textfile metrics
  backup-restore-tester manifest DIR -o manifest.json      hash a source tree for later comparison
  backup-restore-tester validate [-c backups.toml]          parse the config and report problems
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import threading
from importlib.resources import files
from pathlib import Path

from . import __version__, demo
from .checks import build_manifest
from .config import ConfigError, load
from .history import History, format_result, format_status, prometheus
from .report import STRIP, html_report
from .runner import run_test

DEFAULT_CONFIG = "backups.toml"


def default_db() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "backup-restore-tester" / "history.db"


def _write(path: str, text: str) -> None:
    p = Path(path)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)  # atomic, so a scraper never reads a half-written file


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="backup-restore-tester", description="Prove your backups restore.")
    ap.add_argument("--version", action="version", version=f"backup-restore-tester {__version__}")
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="config file (default: backups.toml)")
    ap.add_argument("--db", default=None, help="history database (default: ~/.local/state/backup-restore-tester/history.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_demo = sub.add_parser("demo", help="try it on three made-up backups, two of them broken")
    p_demo.add_argument("-o", "--output", help="also write the HTML status page here")

    p_init = sub.add_parser("init", help="write a commented config file to edit")
    p_init.add_argument("path", nargs="?", default=DEFAULT_CONFIG)

    p_run = sub.add_parser("run", help="restore and check backups")
    p_run.add_argument("backups", nargs="*")
    p_run.add_argument("--json", action="store_true", help="print results as JSON")
    p_run.add_argument("--no-record", action="store_true", help="do not write to the history database")

    p_stat = sub.add_parser("status", help="last run and last proven restore per backup")
    p_stat.add_argument("--json", action="store_true", help="print as JSON")
    p_hist = sub.add_parser("history", help="recent runs")
    p_hist.add_argument("backup", nargs="?")
    p_hist.add_argument("-n", type=int, default=20)

    p_rep = sub.add_parser("report", help="write a static HTML status page")
    p_rep.add_argument("-o", "--output", required=True)

    p_met = sub.add_parser("metrics", help="Prometheus textfile metrics")
    p_met.add_argument("-o", "--output")

    p_man = sub.add_parser("manifest", help="hash a source tree")
    p_man.add_argument("dir")
    p_man.add_argument("-o", "--output", required=True)

    sub.add_parser("validate", help="check the config file")

    for p in sub.choices.values():  # accept -c and --db on either side of the command
        p.add_argument("-c", "--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        p.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    args = ap.parse_args(argv)
    # Turn SIGTERM (systemd stop, kill) into a normal exit so the sandbox is still deleted.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    if args.cmd == "demo":
        return demo.run(args.output)

    if args.cmd == "init":
        try:
            with open(args.path, "x", encoding="utf-8") as f:
                f.write(files(__package__).joinpath("example.toml").read_text(encoding="utf-8"))
        except FileExistsError:
            print(f"{args.path} already exists; not overwritten", file=sys.stderr)
            return 2
        except OSError as e:
            print(f"cannot write {args.path}: {e}", file=sys.stderr)
            return 2
        print(f"wrote {args.path}. Edit the paths, delete the backups you don't need, then run `backup-restore-tester validate`.")
        return 0

    if args.cmd == "manifest":
        root = Path(args.dir)
        if not root.is_dir():
            print(f"not a directory: {root}", file=sys.stderr)
            return 2
        m = build_manifest(root)
        _write(args.output, json.dumps(m, indent=1))
        print(f"wrote {len(m['files'])} file hashes to {args.output}")
        return 0

    try:
        backups = load(args.config)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    if args.cmd == "validate":
        for d in backups:
            print(f"ok  {d.name}: {d.source}, {len(d.checks)} check(s), sandbox={d.sandbox}"
                  + (f", max_age={d.max_age_hours:g}h" if d.max_age_hours is not None else ""))
            if not d.checks and d.max_age_hours is None:
                print(f"    warning: {d.name} has no checks; it only proves the restore produced files")
        return 0

    try:
        db = History(args.db or default_db())
    except (sqlite3.Error, OSError) as e:
        print(f"cannot open the history database {args.db or default_db()}: {e}", file=sys.stderr)
        return 2
    names = [d.name for d in backups]
    try:
        if args.cmd == "run":
            unknown = set(args.backups) - set(names)
            if unknown:
                print(f"unknown backup(s): {', '.join(sorted(unknown))}", file=sys.stderr)
                return 2
            selected = [d for d in backups if not args.backups or d.name in args.backups]
            results = []
            for d in selected:
                r = run_test(d)
                if not args.no_record:
                    db.record(r)
                results.append(r)
                if not args.json:
                    print(format_result(r, colour=True), flush=True)
            if args.json:
                print(json.dumps([r.to_dict() for r in results], indent=2))
            return 0 if all(r.ok for r in results) else 1
        if args.cmd == "status":
            rows = db.status(names)
            print(json.dumps(rows, indent=2) if args.json else format_status(rows))
            return 0
        if args.cmd == "history":
            for run in db.runs(args.backup, args.n):
                bad = [c for c in run["checks"] if not c["ok"]]
                why = run.get("error") or (f"{bad[0]['name']}: {bad[0]['detail']}" if bad else "")
                print(f"{run['started']}  {run['backup']:<20} {'pass' if run['ok'] else 'FAIL'}  {why}")
            return 0
        if args.cmd == "report":
            recent = sorted((r for n in names for r in db.runs(n, STRIP)), key=lambda r: r["started"], reverse=True)
            _write(args.output, html_report(db.status(names), recent))
            print(f"wrote {args.output}")
            return 0
        if args.cmd == "metrics":
            text = prometheus(db.status(names))
            if args.output:
                _write(args.output, text)
            else:
                sys.stdout.write(text)
            return 0
    finally:
        db.close()
    return 2


if __name__ == "__main__":
    sys.exit(main())
