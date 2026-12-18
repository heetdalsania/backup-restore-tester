"""Disk space, hooks, locks, staleness and restore time."""

import json
import os
import time
import zipfile
from collections import namedtuple

import pytest
from conftest import make_fake_tool
from test_backups import backup_from

from backup_restore_tester import backends
from backup_restore_tester.config import ConfigError
from backup_restore_tester.history import History, format_result, prometheus
from backup_restore_tester.proc import run_group
from backup_restore_tester.report import html_report
from backup_restore_tester.runner import run_test

Usage = namedtuple("Usage", "total used free")


def test_a_restore_never_starts_on_a_nearly_full_disk(tmp_path, source_tree, monkeypatch):
    monkeypatch.setattr(backends.shutil, "disk_usage", lambda p: Usage(10e9, 9.5e9, 0.5e9))
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "not enough disk space" in r.error and "sandbox_root" in r.error
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\nmin_free_gb=0.1\n', tmp_path)
    assert run_test(d).ok


def test_a_restore_is_stopped_when_the_disk_fills_up(tmp_path, monkeypatch):
    readings = iter([50e9, 20e9])
    monkeypatch.setattr(backends.shutil, "disk_usage", lambda p: Usage(1e12, 0, next(readings, 0.2e9)))
    (d,) = backup_from('[backup.a]\nsource="command"\nrestore_command="echo x > {target}/f; sleep 60"\n', tmp_path)
    start = time.monotonic()
    r = run_test(d)
    assert not r.ok and "not enough disk space" in r.error and time.monotonic() - start < 20


def test_on_success_and_on_failure_hooks(tmp_path, source_tree):
    log = tmp_path / "hooks"
    hooks = f'on_success="echo ok $BACKUP_NAME >> {log}"\non_failure="echo bad $BACKUP_NAME >> {log}"\n'
    good, bad = backup_from(f'[defaults]\n{hooks}[backup.good]\nsource="dir"\npath="{source_tree}"\n'
                           f'[backup.bad]\nsource="dir"\npath="{tmp_path}/none"\n', tmp_path)
    run_test(good)
    run_test(bad)
    assert log.read_text() == "ok good\nbad bad\n"


def test_restic_never_writes_a_lock(tmp_path, monkeypatch):
    log = tmp_path / "args"
    tool = make_fake_tool(tmp_path, "restic", f'echo "$@" >> {log}\ncase "$*" in *snapshots*) '
                          """echo '[{"id":"abc","time":"2026-01-01T00:00:00Z"}]';; esac""")
    (d,) = backup_from(f'[backup.a]\nsource="restic"\nrepo="/r"\nbinary="{tool}"\nallow_empty=true\n', tmp_path)
    assert run_test(d).ok
    lines = log.read_text().splitlines()
    assert len(lines) == 2 and all("--no-lock" in ln for ln in lines)


def test_a_timeout_lets_the_program_clean_up_first(tmp_path):
    import subprocess

    mark = tmp_path / "released"
    with pytest.raises(subprocess.TimeoutExpired):
        run_group(["/bin/sh", "-c", f"trap 'echo x > {mark}; exit 1' TERM; while :; do sleep 0.1; done"], timeout=1)
    assert mark.exists()
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):  # and one that ignores the request is killed
        run_group(["/bin/sh", "-c", "trap '' TERM; while :; do sleep 0.1; done"], timeout=1)
    assert time.monotonic() - start < 12


def test_newest_file_catches_a_job_that_saves_the_same_old_files(tmp_path, source_tree):
    toml = '[backup.a]\nsource="{}"\npath="{}"\n[[backup.a.checks]]\ntype="newest_file"\nmax_age_hours=48\n'
    (d,) = backup_from(toml.format("dir", source_tree), tmp_path)
    assert run_test(d).ok
    old = time.time() - 10 * 86400
    for dirpath, _, names in os.walk(source_tree):
        for n in names:
            os.utime(os.path.join(dirpath, n), (old, old))
    r = run_test(d)
    assert not r.ok and "240.0 h ago (limit 48 h)" in r.checks[0].detail
    # A zip made today of files last changed in 2020 must not look fresh.
    with zipfile.ZipFile(tmp_path / "b.zip", "w") as z:
        z.writestr(zipfile.ZipInfo("f.txt", (2020, 1, 2, 3, 4, 6)), "x")
    (d,) = backup_from(toml.format("zip", tmp_path / "b.zip"), tmp_path)
    assert not run_test(d).ok
    with pytest.raises(ConfigError, match="copied as a new file"):
        backup_from(toml.format("sqlite", "x.db"), tmp_path)


def test_restore_time_is_measured_and_reported(tmp_path, source_tree):
    (d,) = backup_from('[backup.a]\nsource="command"\nrestore_command="sleep 1; echo x > {target}/f"\n', tmp_path)
    r = run_test(d)
    assert r.restore_seconds >= 1 and " in 1." in format_result(r)
    h = History(tmp_path / "h.db")
    h.record(r)
    rows = h.status(["a"])
    h.close()
    assert "backup_restore_duration_seconds{backup=\"a\"} 1." in prometheus(rows)
    assert "Restored in 1 s" in html_report(rows, [json.loads(json.dumps(r.to_dict()))])
