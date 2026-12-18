import json
import os
import shutil
import tarfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import make_fake_tool

from backup_restore_tester import backends
from backup_restore_tester.checks import build_manifest
from backup_restore_tester.cli import main
from backup_restore_tester.config import ConfigError, load, parse
from backup_restore_tester.history import History, format_status, prometheus
from backup_restore_tester.report import html_report
from backup_restore_tester.runner import run_test


def backup_from(toml_text: str, tmp_path: Path):
    cfg = tmp_path / "backups.toml"
    cfg.write_text(toml_text)
    return load(cfg)


def make_tar(source: Path, dest: Path) -> Path:
    with tarfile.open(dest, "w:gz") as tf:
        tf.add(source, arcname=".")
    return dest


# --- config -----------------------------------------------------------------------------


def test_config_requires_a_backup(tmp_path):
    with pytest.raises(ConfigError, match="no backups"):
        parse({}, tmp_path)


def test_config_rejects_unknown_source(tmp_path):
    with pytest.raises(ConfigError, match="source must be"):
        parse({"backup": {"x": {"source": "ftp"}}}, tmp_path)


def test_config_requires_source_keys(tmp_path):
    with pytest.raises(ConfigError, match="needs 'repo'"):
        parse({"backup": {"x": {"source": "restic"}}}, tmp_path)


def test_config_rejects_unknown_check(tmp_path):
    with pytest.raises(ConfigError, match="checks\\[0\\]"):
        parse({"backup": {"x": {"source": "dir", "path": ".", "checks": [{"type": "magic"}]}}}, tmp_path)


def test_config_docker_needs_image(tmp_path):
    with pytest.raises(ConfigError, match="docker_image"):
        parse({"backup": {"x": {"source": "dir", "path": ".", "sandbox": "docker"}}}, tmp_path)


def test_config_resolves_relative_paths_and_defaults(tmp_path):
    backups = parse(
        {"defaults": {"max_age_hours": 30}, "backup": {"a": {"source": "tar", "path": "backups/*.tgz"}}}, tmp_path
    )
    assert backups[0].opt("path") == str(tmp_path / "backups/*.tgz")
    assert backups[0].max_age_hours == 30


def test_config_bad_number(tmp_path):
    with pytest.raises(ConfigError, match="max_age_hours must be a number"):
        parse({"backup": {"a": {"source": "dir", "path": ".", "max_age_hours": "soon"}}}, tmp_path)


# --- file backends ------------------------------------------------------------------------


def test_dir_backup_passes_with_checks(tmp_path, source_tree):
    (d,) = backup_from(
        f"""
[backup.app]
source = "dir"
path = "{source_tree}"
[[backup.app.checks]]
type = "file_exists"
paths = ["config.yml", "photos"]
[[backup.app.checks]]
type = "min_files"
path = "photos"
count = 5
[[backup.app.checks]]
type = "sqlite"
path = "app.db"
min_rows = {{ users = 10 }}
query = "SELECT name FROM users WHERE id = 1"
expect = "u0"
""",
        tmp_path,
    )
    r = run_test(d)
    assert r.ok, r.checks
    assert r.restored_files == 7
    assert r.sandbox is None  # cleaned up


def test_sandbox_is_removed_and_source_untouched(tmp_path, source_tree):
    before = build_manifest(source_tree)["files"]
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\nsandbox_root="{tmp_path / "sb"}"\n', tmp_path)
    r = run_test(d)
    assert r.ok
    assert list((tmp_path / "sb").iterdir()) == []
    assert build_manifest(source_tree)["files"] == before


def test_keep_sandbox(tmp_path, source_tree):
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\nkeep_sandbox=true\n', tmp_path)
    r = run_test(d)
    assert r.sandbox and Path(r.sandbox, "restore", "config.yml").exists()
    shutil.rmtree(r.sandbox)


def test_tar_picks_newest_archive(tmp_path, source_tree):
    bk = tmp_path / "bk"
    bk.mkdir()
    old = make_tar(source_tree, bk / "old.tgz")
    os.utime(old, (1_000_000, 1_000_000))
    (source_tree / "new-only.txt").write_text("fresh")
    make_tar(source_tree, bk / "new.tgz")
    (d,) = backup_from(
        f'[backup.a]\nsource="tar"\npath="{bk}/*.tgz"\n[[backup.a.checks]]\ntype="file_exists"\npath="new-only.txt"\n', tmp_path
    )
    r = run_test(d)
    assert r.ok and r.snapshot_id == "new.tgz"


def test_corrupt_tar_fails_cleanly(tmp_path):
    bad = tmp_path / "x.tgz"
    bad.write_bytes(b"\x1f\x8b\x08\x00garbage" * 20)
    (d,) = backup_from(f'[backup.a]\nsource="tar"\npath="{bad}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "restore failed" in r.error


def test_truncated_tgz_fails_cleanly(tmp_path, source_tree):
    (source_tree / "big.bin").write_bytes(os.urandom(400_000))
    whole = make_tar(source_tree, tmp_path / "whole.tgz")
    cut = tmp_path / "cut.tgz"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 2])
    (d,) = backup_from(f'[backup.a]\nsource="tar"\npath="{cut}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "EOFError" in r.error


def test_unexpected_backend_exception_is_a_failure(tmp_path, monkeypatch, source_tree):
    def boom(backup, target):
        raise KeyError("surprise")

    monkeypatch.setitem(backends.BACKENDS, "dir", boom)
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "KeyError" in r.error


def test_tar_path_traversal_is_blocked(tmp_path):
    evil = tmp_path / "evil.tar"
    payload = tmp_path / "payload"
    payload.write_text("pwned")
    with tarfile.open(evil, "w") as tf:
        tf.add(payload, arcname="../../escaped.txt")
    (d,) = backup_from(f'[backup.a]\nsource="tar"\npath="{evil}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok
    assert not (tmp_path / "escaped.txt").exists()


def test_zip_backup_and_traversal(tmp_path, source_tree):
    good = tmp_path / "b.zip"
    with zipfile.ZipFile(good, "w") as zf:
        for f in source_tree.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(source_tree))
    (d,) = backup_from(f'[backup.a]\nsource="zip"\npath="{good}"\n[[backup.a.checks]]\ntype="min_files"\ncount=7\n', tmp_path)
    assert run_test(d).ok

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../zip-escaped.txt", "x")
    (d,) = backup_from(f'[backup.a]\nsource="zip"\npath="{evil}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "unsafe path" in r.error


def test_sqlite_source_and_corruption(tmp_path, source_tree):
    (d,) = backup_from(
        f'[backup.a]\nsource="sqlite"\npath="{source_tree / "app.db"}"\n'
        '[[backup.a.checks]]\ntype="sqlite"\npath="app.db"\nmin_rows={users=12}\n',
        tmp_path,
    )
    assert run_test(d).ok

    broken = tmp_path / "broken.db"
    broken.write_bytes(b"SQLite format 3\x00" + b"\x00" * 50 + os.urandom(4000))
    (d,) = backup_from(f'[backup.a]\nsource="sqlite"\npath="{broken}"\n', tmp_path)
    assert not run_test(d).ok


def test_sqlite_check_catches_too_few_rows(tmp_path, source_tree):
    (d,) = backup_from(
        f'[backup.a]\nsource="dir"\npath="{source_tree}"\n'
        '[[backup.a.checks]]\ntype="sqlite"\npath="app.db"\nmin_rows={users=1000}\n',
        tmp_path,
    )
    r = run_test(d)
    assert not r.ok and "users: 12 rows" in r.checks[0].detail


def test_empty_restore_fails(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{empty}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "no files" in r.error


def test_missing_backup(tmp_path):
    (d,) = backup_from(f'[backup.a]\nsource="tar"\npath="{tmp_path}/nothing-*.tgz"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "no backup found" in r.error


# --- checks -------------------------------------------------------------------------------


def test_manifest_detects_missing_and_changed(tmp_path, source_tree):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps(build_manifest(source_tree)))
    backup = tmp_path / "backup"
    shutil.copytree(source_tree, backup)
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{backup}"\n[[backup.a.checks]]\ntype="manifest"\nmanifest="{manifest}"\n', tmp_path)
    assert run_test(d).ok

    (backup / "photos" / "img0.jpg").write_bytes(b"bitrot")
    (backup / "config.yml").unlink()
    r = run_test(d)
    assert not r.ok
    detail = r.checks[0].detail
    assert "missing 1" in detail and "changed 1" in detail


def test_manifest_sampling(tmp_path, source_tree):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps(build_manifest(source_tree)))
    (d,) = backup_from(
        f'[backup.a]\nsource="dir"\npath="{source_tree}"\n[[backup.a.checks]]\ntype="manifest"\nmanifest="{manifest}"\nsample=3\n', tmp_path
    )
    r = run_test(d)
    assert r.ok and r.checks[0].detail.startswith("3/3")


def test_command_check(tmp_path, source_tree):
    (d,) = backup_from(
        f"""[backup.a]
source="dir"
path="{source_tree}"
[[backup.a.checks]]
type="command"
run="grep -q 'port: 8080' config.yml && test -n \\"$RESTORE_ROOT\\" && echo fine"
expect_output="fine"
[[backup.a.checks]]
type="command"
name="must fail"
run="exit 3"
""",
        tmp_path,
    )
    r = run_test(d)
    assert r.checks[0].ok, r.checks[0]
    assert not r.checks[1].ok and "exit 3" in r.checks[1].detail
    assert not r.ok


def test_command_check_timeout(tmp_path, source_tree):
    (d,) = backup_from(
        f'[backup.a]\nsource="dir"\npath="{source_tree}"\n[[backup.a.checks]]\ntype="command"\nrun="sleep 5"\ntimeout=1\n', tmp_path
    )
    r = run_test(d)
    assert not r.ok and "timed out" in r.checks[0].detail


def test_check_cannot_escape_root(tmp_path, source_tree):
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\n[[backup.a.checks]]\ntype="file_exists"\npath="../../etc/passwd"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "escapes" in r.checks[0].detail


def test_min_bytes(tmp_path, source_tree):
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\n[[backup.a.checks]]\ntype="min_bytes"\npath="photos"\nbytes=20000\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "need ≥" in r.checks[0].detail


def test_http_check(tmp_path, source_tree):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"healthy")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/health"
        (d,) = backup_from(
            f'[backup.a]\nsource="dir"\npath="{source_tree}"\n[[backup.a.checks]]\ntype="http"\nurl="{url}"\ncontains="healthy"\n', tmp_path
        )
        assert run_test(d).ok
        (d,) = backup_from(
            f'[backup.a]\nsource="dir"\npath="{source_tree}"\n[[backup.a.checks]]\ntype="http"\nurl="{url}"\ncontains="nope"\nwait_seconds=1\n',
            tmp_path,
        )
        assert not run_test(d).ok
    finally:
        srv.shutdown()


# --- freshness ----------------------------------------------------------------------------


def test_freshness(tmp_path, source_tree):
    tgz = make_tar(source_tree, tmp_path / "b.tgz")
    two_days_ago = (datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()
    os.utime(tgz, (two_days_ago, two_days_ago))
    (d,) = backup_from(f'[backup.a]\nsource="tar"\npath="{tgz}"\nmax_age_hours=26\n', tmp_path)
    r = run_test(d)
    assert not r.ok
    assert r.checks[0].name == "freshness" and "48." in r.checks[0].detail


def test_parse_time_variants():
    assert backends.parse_time("2024-05-01T10:00:00.123456789Z").microsecond == 123456
    assert backends.parse_time("2024-05-01T10:00:00+02:00").utcoffset() == timedelta(hours=2)
    assert backends.parse_time("2024-05-01T10:00:00").tzinfo is not None
    assert backends.parse_time("2024-05-01T10:00:00.5-07:00").microsecond == 500000


# --- tool backends via fake CLIs ----------------------------------------------------------


def test_restic_backend_with_fake_cli(tmp_path, source_tree):
    now = datetime.now(timezone.utc)
    snaps = [
        {"id": "aaa111", "time": (now - timedelta(hours=50)).isoformat().replace("+00:00", "Z"), "paths": ["/srv"]},
        {"id": "bbb222", "time": (now - timedelta(hours=2)).isoformat().replace("+00:00", "000Z"), "paths": ["/srv"]},
    ]
    (tmp_path / "snaps.json").write_text(json.dumps(snaps))
    log = tmp_path / "restic.log"
    fake = make_fake_tool(
        tmp_path / "bin",
        "restic",
        f"""
        echo "$@" >> {log}
        for a in "$@"; do
          case "$a" in
            snapshots) cat {tmp_path / 'snaps.json'}; exit 0;;
            restore) shift 0;;
          esac
        done
        # restore: copy the source tree into the --target directory
        while [ $# -gt 0 ]; do
          if [ "$1" = "--target" ]; then cp -R {source_tree}/. "$2"/; exit 0; fi
          shift
        done
        exit 9
        """,
    )
    (tmp_path / "pw").write_text("secret")
    (d,) = backup_from(
        f'[backup.a]\nsource="restic"\nrepo="/repo"\nbinary="{fake}"\npassword_file="{tmp_path / "pw"}"\ntag="nightly"\nmax_age_hours=26\n'
        '[[backup.a.checks]]\ntype="sqlite"\npath="app.db"\n',
        tmp_path,
    )
    r = run_test(d)
    assert r.ok, (r.error, r.checks)
    assert r.snapshot_id == "bbb222"
    calls = log.read_text()
    assert "--tag nightly" in calls and "restore bbb222" in calls and "--password-file" in calls


def test_restic_failure_surfaces_stderr(tmp_path):
    fake = make_fake_tool(tmp_path / "bin", "restic", 'echo "Fatal: wrong password or no key found" >&2; exit 1\n')
    (d,) = backup_from(f'[backup.a]\nsource="restic"\nrepo="/repo"\nbinary="{fake}"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "wrong password" in r.error


def test_missing_binary(tmp_path):
    (d,) = backup_from(f'[backup.a]\nsource="restic"\nrepo="/repo"\nbinary="{tmp_path}/no-such-restic"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "command not found" in r.error


def test_borg_backend_with_fake_cli(tmp_path, source_tree):
    listing = {"archives": [
        {"name": "host-2024-01-01", "time": "2024-01-01T03:00:00.000000"},
        {"name": "host-2024-01-02", "time": "2024-01-02T03:00:00.000000"},
    ]}
    (tmp_path / "list.json").write_text(json.dumps(listing))
    log = tmp_path / "borg.log"
    fake = make_fake_tool(
        tmp_path / "bin",
        "borg",
        f"""
        echo "$@ pass=$BORG_PASSCOMMAND" >> {log}
        case "$1" in
          list) cat {tmp_path / 'list.json'};;
          extract) cp -R {source_tree}/. ./;;
          *) exit 2;;
        esac
        """,
    )
    (tmp_path / "pp").write_text("x")
    (d,) = backup_from(f'[backup.a]\nsource="borg"\nrepo="/r"\nbinary="{fake}"\npassphrase_file="{tmp_path / "pp"}"\n', tmp_path)
    r = run_test(d)
    assert r.ok, r.error
    assert r.snapshot_id == "host-2024-01-02"
    assert "extract /r::host-2024-01-02" in log.read_text()
    assert "pass=cat" in log.read_text()


def test_kopia_backend_with_fake_cli(tmp_path, source_tree):
    listing = [{"id": "k1", "startTime": "2024-03-01T00:00:00Z", "source": {"path": "/srv"}}]
    (tmp_path / "k.json").write_text(json.dumps(listing))
    fake = make_fake_tool(
        tmp_path / "bin",
        "kopia",
        f"""
        if [ "$2" = "list" ]; then cat {tmp_path / 'k.json'}; exit 0; fi
        if [ "$2" = "restore" ]; then cp -R {source_tree}/. "$4"/; exit 0; fi
        exit 4
        """,
    )
    (d,) = backup_from(f'[backup.a]\nsource="kopia"\nbinary="{fake}"\n', tmp_path)
    r = run_test(d)
    assert r.ok, r.error
    assert r.snapshot_id == "k1"


def test_command_backend(tmp_path, source_tree):
    (d,) = backup_from(
        f'[backup.a]\nsource="command"\nrestore_command="cp -R {source_tree}/. {{target}}/"\n'
        'snapshot_time_command="echo 2024-06-01T00:00:00Z"\n',
        tmp_path,
    )
    r = run_test(d)
    assert r.ok and r.snapshot_time.startswith("2024-06-01")


def test_named_snapshot_not_found(tmp_path):
    (tmp_path / "s.json").write_text(json.dumps([{"id": "abc", "time": "2024-01-01T00:00:00Z"}]))
    fake = make_fake_tool(tmp_path / "bin", "restic", f"cat {tmp_path / 's.json'}\n")
    (d,) = backup_from(f'[backup.a]\nsource="restic"\nrepo="/r"\nbinary="{fake}"\nsnapshot="zzz"\n', tmp_path)
    r = run_test(d)
    assert not r.ok and "not found" in r.error


def test_docker_sandbox_runs_command_checks_in_container(tmp_path, source_tree):
    log = tmp_path / "docker.log"
    fake = make_fake_tool(tmp_path / "bin", "docker", f'echo "$@" >> {log}\necho container-ok\n')
    (d,) = backup_from(
        f'[backup.a]\nsource="dir"\npath="{source_tree}"\nsandbox="docker"\ndocker_image="postgres:16"\ndocker_binary="{fake}"\n'
        '[[backup.a.checks]]\ntype="command"\nrun="pg_restore --list dump"\nexpect_output="container-ok"\n',
        tmp_path,
    )
    r = run_test(d)
    assert r.ok, r.checks
    call = log.read_text()
    assert "--network none" in call and "postgres:16" in call and ":/restore" in call


# --- failure hook, history, reports, CLI --------------------------------------------------


def test_on_failure_hook(tmp_path):
    out = tmp_path / "hook.json"
    (d,) = backup_from(
        f'[backup.broken]\nsource="tar"\npath="{tmp_path}/none.tgz"\non_failure="cat > {out}; echo $BACKUP_NAME >> {out}.name"\n', tmp_path
    )
    run_test(d)
    assert json.loads(out.read_text())["backup"] == "broken"
    assert Path(f"{out}.name").read_text().strip() == "broken"


def test_history_status_and_reports(tmp_path, source_tree):
    (good,) = backup_from(f'[backup.app]\nsource="dir"\npath="{source_tree}"\n', tmp_path)
    (bad,) = backup_from(f'[backup.app]\nsource="tar"\npath="{tmp_path}/none.tgz"\n', tmp_path)
    h = History(tmp_path / "h.db")
    h.record(run_test(good, now=datetime.now(timezone.utc) - timedelta(hours=5)))
    h.record(run_test(bad))
    h.record(run_test(bad))
    (st,) = h.status(["app", "never-run"])[:1]
    assert st["last_ok"] is False and st["failing_streak"] == 2
    assert 4.5 < st["proven_age_hours"] < 5.5
    rows = h.status(["app", "never-run"])
    assert rows[1]["last_run"] is None
    text = format_status(rows)
    assert "FAIL×2" in text and "never" in text
    prom = prometheus(rows)
    assert 'backup_restore_failing_streak{backup="app"} 2' in prom
    assert 'backup_restore_last_run_ok{backup="app"} 0' in prom
    page = html_report(rows, h.runs())
    assert "<table>" in page and "no backup found" in page
    h.close()


def test_html_report_escapes(tmp_path):
    rows = [{"backup": "<script>", "last_run": None, "last_ok": None, "last_error": "<b>", "last_proven": None,
             "proven_age_hours": None, "failing_streak": 0}]
    page = html_report(rows, [])
    assert "<script>" not in page and "&lt;script&gt;" in page


def test_cli_end_to_end(tmp_path, source_tree, capsys):
    cfg = tmp_path / "backups.toml"
    cfg.write_text(
        f'[backup.app]\nsource="dir"\npath="{source_tree}"\n[[backup.app.checks]]\ntype="min_files"\ncount=1\n'
        f'[backup.gone]\nsource="tar"\npath="{tmp_path}/missing.tgz"\n'
    )
    db = str(tmp_path / "h.db")
    assert main(["-c", str(cfg), "--db", db, "validate"]) == 0
    assert main(["-c", str(cfg), "--db", db, "run", "app"]) == 0
    assert main(["-c", str(cfg), "--db", db, "run"]) == 1
    assert main(["-c", str(cfg), "--db", db, "run", "nope"]) == 2
    assert main(["-c", str(cfg), "--db", db, "run", "--json", "app"]) == 0
    out = capsys.readouterr().out
    assert '"backup": "app"' in out and "[PASS] app" in out and "[FAIL] gone" in out
    assert main(["-c", str(cfg), "--db", db, "status"]) == 0
    assert main(["-c", str(cfg), "--db", db, "history", "-n", "5"]) == 0
    assert main(["-c", str(cfg), "--db", db, "report", "-o", str(tmp_path / "r.html")]) == 0
    assert main(["-c", str(cfg), "--db", db, "metrics", "-o", str(tmp_path / "m.prom")]) == 0
    assert "backup_restore_last_success_timestamp_seconds" in (tmp_path / "m.prom").read_text()
    assert main(["manifest", str(source_tree), "-o", str(tmp_path / "man.json")]) == 0
    assert len(json.loads((tmp_path / "man.json").read_text())["files"]) == 7


def test_cli_bad_config(tmp_path, capsys):
    assert main(["-c", str(tmp_path / "nope.toml"), "validate"]) == 2
    (tmp_path / "bad.toml").write_text("[backup.x\n")
    assert main(["-c", str(tmp_path / "bad.toml"), "validate"]) == 2
    assert "invalid TOML" in capsys.readouterr().err
