"""Ways a backup checker could say PASS when it should not, or fail on a healthy backup."""

import io
import os
import sqlite3
import tarfile
from pathlib import Path

import pytest
from test_backups import backup_from

from backup_restore_tester.cli import main
from backup_restore_tester.config import ConfigError, load, parse
from backup_restore_tester.history import prometheus
from backup_restore_tester.runner import run_test


@pytest.mark.parametrize("repo", [
    "ssh://backup@nas/./home", "backup@nas:/srv/borg", "sftp:u@h:/r", "s3:s3.amazonaws.com/b", "rest:https://h:8000/", "rclone:r:b"])
def test_remote_repositories_are_not_treated_as_paths(repo, tmp_path):
    assert parse({"backup": {"x": {"source": "restic", "repo": repo}}}, tmp_path)[0].opt("repo") == repo


def test_local_repositories_resolve_against_the_backup_file(tmp_path):
    for repo, want in (("backups/r", tmp_path / "backups/r"), ("/mnt/r", "/mnt/r"), ("~/r", Path.home() / "r")):
        assert parse({"backup": {"x": {"source": "borg", "repo": repo}}}, tmp_path)[0].opt("repo") == str(want)


@pytest.mark.parametrize("backup, message", [
    ({"max_age_hour": 1}, "did you mean 'max_age_hours'"),
    ({"check": []}, "did you mean 'checks'"),
    ({"tag": "x"}, "unknown key 'tag'"),
    ({"checks": [{"type": "sqlite", "path": "x", "min_row": {"t": 1}}]}, "did you mean 'min_rows'"),
    ({"checks": [{"type": "min_files"}]}, "needs 'count'"),
    ({"checks": [{"type": "min_files", "count": "ten"}]}, "whole number"),
    ({"checks": [{"type": "file_exists"}]}, "needs 'path' or 'paths'"),
    ({"checks": {"type": "min_files", "count": 1}}, "write each check as"),
    ({"keep_sandbox": "false"}, "true or false"),
])
def test_mistakes_in_the_backup_file_are_errors(backup, message, tmp_path):
    with pytest.raises(ConfigError, match=message.replace("[", r"\[")):
        parse({"backup": {"x": {"source": "dir", "path": ".", **backup}}}, tmp_path)


def test_defaults_may_hold_keys_for_other_sources_but_not_typos(tmp_path):
    backup = {"x": {"source": "dir", "path": "."}}
    parse({"defaults": {"password_file": "p"}, "backup": backup}, tmp_path)
    with pytest.raises(ConfigError, match="unknown key"):
        parse({"defaults": {"max_age": 3}, "backup": backup}, tmp_path)


def test_shipped_example_is_valid():
    backups = load(Path(__file__).parent.parent / "examples/backups.toml")
    assert {d.name: d for d in backups}["home"].opt("repo") == "ssh://backup@nas/./home"


def test_sqlite_path_with_uri_characters_opens_the_right_file(tmp_path):
    db = tmp_path / "we#ird%20?.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (a)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    before = [db]
    toml = (f'[backup.a]\nsource="sqlite"\npath="{tmp_path}/we#ird*"\n[[backup.a.checks]]\ntype="sqlite"\n'
            f'path="{db.name}"\nmin_rows={{ t = 1 }}\n')
    (tmp_path / "cfg").mkdir()
    (d,) = backup_from(toml, tmp_path / "cfg")
    r = run_test(d)
    assert r.ok, (r.error, r.checks)
    assert [p for p in sorted(tmp_path.iterdir()) if p.name != "cfg"] == before


def _tar(path, members):
    with tarfile.open(path, "w:gz") as tf:
        for name, kind, data in members:
            m = tarfile.TarInfo(name)
            m.type = kind
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                m.linkname = data
                tf.addfile(m)
            else:
                m.size = len(data)
                tf.addfile(m, io.BytesIO(data))


def test_tar_with_system_symlinks_and_pipes_restores(tmp_path):
    _tar(tmp_path / "b.tgz", [("a.txt", tarfile.REGTYPE, b"hi"), ("localtime", tarfile.SYMTYPE, "/etc/localtime"),
                              ("up", tarfile.SYMTYPE, "../../x"), ("pipe", tarfile.FIFOTYPE, b"")])
    (d,) = backup_from(f'[backup.a]\nsource="tar"\npath="{tmp_path}/b.tgz"\n[[backup.a.checks]]\ntype="command"\n'
                      'run="test -L localtime && test ! -e pipe && cat a.txt"\n', tmp_path)
    r = run_test(d)
    assert r.ok, (r.error, r.checks)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE])
def test_tar_cannot_write_through_a_link_out_of_the_sandbox(kind, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("original")
    link = str(outside) if kind == tarfile.SYMTYPE else str(outside / "f")
    name = "l/f" if kind == tarfile.SYMTYPE else "l"
    _tar(tmp_path / "b.tgz", [("l", kind, link), (name, tarfile.REGTYPE, b"overwritten")])
    (d,) = backup_from(f'[backup.a]\nsource="tar"\npath="{tmp_path}/b.tgz"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and (outside / "f").read_text() == "original" and len(list(outside.iterdir())) == 1


def test_odd_backup_names_and_unusable_sandbox_are_handled(tmp_path, source_tree):
    (d,) = backup_from(f'[backup."a/b c"]\nsource="dir"\npath="{source_tree}"\n', tmp_path)
    assert run_test(d).ok
    d.sandbox_root = str(tmp_path / "file")
    (tmp_path / "file").write_text("")
    r = run_test(d)
    assert not r.ok and "could not create the sandbox" in r.error


def test_snapshot_from_the_future_is_not_fresh(tmp_path, source_tree):
    os.utime(source_tree, (4e9, 4e9))
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\nmax_age_hours=5\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "future" in r.checks[0].detail


def test_options_work_after_the_command(tmp_path, source_tree, capsys):
    cfg = tmp_path / "x.toml"
    cfg.write_text(f'[backup.a]\nsource="dir"\npath="{source_tree}"\n')
    assert main(["run", "-c", str(cfg), "--db", str(tmp_path / "h.db")]) == 0
    assert main(["-c", str(cfg), "--db", str(tmp_path / "h.db"), "status"]) == 0
    assert "pass" in capsys.readouterr().out


def test_unusable_history_database_is_a_clear_error(tmp_path, source_tree, capsys):
    cfg = tmp_path / "x.toml"
    cfg.write_text(f'[backup.a]\nsource="dir"\npath="{source_tree}"\n')
    assert main(["run", "-c", str(cfg), "--db", str(tmp_path)]) == 2
    assert "history database" in capsys.readouterr().err


def test_prometheus_labels_are_escaped():
    row = {"backup": 'a"b\\c', "last_ok": True, "last_proven": None, "failing_streak": 0}
    assert 'backup="a\\"b\\\\c"' in prometheus([row])
