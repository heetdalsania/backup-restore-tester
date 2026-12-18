"""Nothing a test starts may outlive it: processes, containers or restored data."""

import os
import shutil
import signal
import subprocess
import sys
import time

import pytest
from test_backups import backup_from

from backup_restore_tester.runner import run_test


def _docker_works() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


needs_docker = pytest.mark.skipif(not _docker_works(), reason="docker is not running")


def _wait_gone(pid: int) -> bool:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def test_timeout_stops_the_commands_children(tmp_path, source_tree):
    pid = tmp_path / "pid"
    (d,) = backup_from(
        f'[backup.a]\nsource="dir"\npath="{source_tree}"\n[[backup.a.checks]]\ntype="command"\n'
        f'run="sleep 30 & echo $! > {pid}; wait"\ntimeout=1\n', tmp_path)
    t = time.monotonic()
    r = run_test(d)
    assert not r.ok and "timed out" in r.checks[0].detail
    assert time.monotonic() - t < 10
    assert _wait_gone(int(pid.read_text()))


def test_read_only_restored_directories_are_deleted(tmp_path, source_tree):
    sb = tmp_path / "sb"
    (d,) = backup_from(
        f'[backup.a]\nsource="dir"\npath="{source_tree}"\nsandbox_root="{sb}"\n[[backup.a.checks]]\ntype="command"\n'
        'run="mkdir -p ro/deep && echo x > ro/deep/f && chmod 500 ro/deep && chmod 0 ro"\n', tmp_path)
    r = run_test(d)
    assert r.ok, r.checks
    assert r.cleanup_error is None and r.sandbox is None and list(sb.iterdir()) == []


def test_failed_cleanup_is_reported(tmp_path, source_tree, monkeypatch):
    (d,) = backup_from(f'[backup.a]\nsource="dir"\npath="{source_tree}"\nsandbox_root="{tmp_path / "sb"}"\n', tmp_path)
    with monkeypatch.context() as m:
        m.setattr(shutil, "rmtree", lambda *a, **k: None)
        r = run_test(d)
    assert "still at" in r.cleanup_error and r.sandbox in r.cleanup_error


def test_sigterm_deletes_the_sandbox(tmp_path, source_tree):
    sb, cfg, started = tmp_path / "sb", tmp_path / "d.toml", tmp_path / "started"
    cfg.write_text(f'[backup.a]\nsource="dir"\npath="{source_tree}"\nsandbox_root="{sb}"\n[[backup.a.checks]]\n'
                   f'type="command"\nrun="echo $$ > {started}; sleep 30"\n')
    p = subprocess.Popen([sys.executable, "-m", "backup_restore_tester", "-c", str(cfg), "--db", str(tmp_path / "h.db"), "run"])
    for _ in range(100):
        if started.exists() and started.read_text().strip():
            break
        time.sleep(0.1)
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 143
    assert list(sb.iterdir()) == []
    assert _wait_gone(int(started.read_text()))


# --- real Docker --------------------------------------------------------------------------

IMAGE = "alpine:3"


def _docker_backup(tmp_path, source_tree, check: str, extra: str = ""):
    # Colima and some Docker Desktop setups share only the home folder with their VM.
    probe = subprocess.run(["docker", "run", "--rm", "-v", f"{source_tree}:/p", IMAGE, "test", "-f", "/p/config.yml"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip(f"docker cannot see {tmp_path}; pass --basetemp with a folder it shares")
    (d,) = backup_from(
        f'[backup.a]\nsource="dir"\npath="{source_tree}"\nsandbox="docker"\ndocker_image="{IMAGE}"\n'
        f'sandbox_root="{tmp_path / "sb"}"\n{extra}\n[[backup.a.checks]]\ntype="command"\n{check}\n', tmp_path)
    return d


@needs_docker
def test_real_docker_sees_the_restored_files_and_has_no_network(tmp_path, source_tree):
    r = run_test(_docker_backup(tmp_path, source_tree, 'run="cat config.yml; ls /sys/class/net"\nexpect_output="port: 8080"'))
    assert r.ok, r.checks
    r = run_test(_docker_backup(tmp_path, source_tree, 'run="wget -q -T 3 -O- http://1.1.1.1"'))
    assert not r.ok


@needs_docker
def test_real_docker_user(tmp_path, source_tree):
    r = run_test(_docker_backup(tmp_path, source_tree, 'run="id -u"\nexpect_output="65534"', 'docker_user="65534"'))
    assert r.ok, r.checks


@needs_docker
def test_real_docker_timeout_removes_the_container(tmp_path, source_tree):
    r = run_test(_docker_backup(tmp_path, source_tree, 'run="sleep 300"\ntimeout=3'))
    assert "timed out" in r.checks[0].detail
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "name=backup-restore-tester-"], capture_output=True, text=True)
    assert left.stdout.strip() == ""


@needs_docker
def test_real_docker_files_written_as_root_are_deleted(tmp_path, source_tree):
    r = run_test(_docker_backup(tmp_path, source_tree, 'run="mkdir -p rootonly && echo x > rootonly/f && chmod 700 rootonly"'))
    assert r.ok, r.checks
    assert r.cleanup_error is None and list((tmp_path / "sb").iterdir()) == []
