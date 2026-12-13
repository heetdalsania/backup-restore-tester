import os
import sqlite3
import stat
import textwrap
from pathlib import Path

import pytest


@pytest.fixture
def source_tree(tmp_path: Path) -> Path:
    """A small app data directory: files, a nested dir and a SQLite database."""
    root = tmp_path / "src"
    (root / "photos").mkdir(parents=True)
    for i in range(5):
        (root / "photos" / f"img{i}.jpg").write_bytes(os.urandom(2048))
    (root / "config.yml").write_text("port: 8080\n")
    con = sqlite3.connect(root / "app.db")
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    con.executemany("INSERT INTO users (name) VALUES (?)", [(f"u{i}",) for i in range(12)])
    con.commit()
    con.close()
    return root


def make_fake_tool(bin_dir: Path, name: str, script: str) -> Path:
    """Write an executable shell script standing in for restic/borg/kopia/docker."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + textwrap.dedent(script))
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p
