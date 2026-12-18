"""`backup-restore-tester demo`: three small backups, two of them broken, so the tool can be tried with no setup."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tarfile
import tempfile
from pathlib import Path

from .config import load
from .history import History, format_result
from .report import html_report
from .runner import run_test
from .term import paint

CONFIG = """\
# A good backup: the files are there and the database opens with its rows.
[backup.good-backup]
source = "tar"
path = "good.tar.gz"
max_age_hours = 26

[[backup.good-backup.checks]]
type = "min_files"
path = "app/photos"
count = 20

[[backup.good-backup.checks]]
type = "sqlite"
path = "app/app.db"
min_rows = { users = 10 }

# The upload was cut off half way. The file exists and looks recent.
[backup.cut-off-upload]
source = "tar"
path = "cut-off.tar.gz"

# The archive is intact, but the database was dumped before its data was loaded.
[backup.empty-database]
source = "tar"
path = "empty-db.tar.gz"

[[backup.empty-database.checks]]
type = "sqlite"
path = "app/app.db"
min_rows = { users = 10 }
"""


def _app(root: Path, users: int) -> None:
    (root / "photos").mkdir(parents=True)
    for i in range(24):
        (root / "photos" / f"img_{i:03}.jpg").write_bytes(os.urandom(4096))
    con = sqlite3.connect(root / "app.db")
    with con:
        con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        con.executemany("INSERT INTO users (name) VALUES (?)", [(f"user{i}",) for i in range(users)])
    con.close()


def build(root: Path) -> Path:
    """Write the example backups and their config file under `root`. Returns the config file."""
    for archive, users in (("good", 12), ("empty-db", 0)):
        app = root / f"src-{archive}" / "app"
        _app(app, users)
        with tarfile.open(root / f"{archive}.tar.gz", "w:gz") as t:
            t.add(app, arcname="app")
    data = (root / "good.tar.gz").read_bytes()
    (root / "cut-off.tar.gz").write_bytes(data[: len(data) // 2])
    config = root / "backups.toml"
    config.write_text(CONFIG, encoding="utf-8")
    return config


def run(report: str | None = None) -> int:
    """Run the demo. Exits 0 when the tests behave as designed: one passes, two fail."""
    root = Path(tempfile.mkdtemp(prefix="backup-restore-tester-demo-"))
    try:
        print("Three example backups. All three files exist and are recent. Can they be restored?\n")
        history = History(root / "history.db")
        try:
            results = []
            backups = load(build(root))
            for d in backups:
                r = run_test(d)
                history.record(r)
                results.append(r)
                print(format_result(r, colour=True) + "\n")
            if report:
                Path(report).write_text(html_report(history.status([d.name for d in backups]), history.runs()), encoding="utf-8")
                print(f"wrote {report}\n")
        finally:
            history.close()
        print("A check that only asks " + paint('"is there a recent file?"', "bold", True) + " would have passed all three.")
        print("Next: `backup-restore-tester init` writes a config file to edit for your own backups.")
        return 0 if [r.ok for r in results] == [True, False, False] else 1
    finally:
        shutil.rmtree(root, ignore_errors=True)
