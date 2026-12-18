"""The same tests against the real restic, borg and kopia programs, on throwaway local repositories.

Each test is skipped when the program is not installed. Nothing outside tmp_path is read or written:
caches and config are redirected there too.
"""

import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from test_backups import backup_from

from backup_restore_tester.runner import run_test

PASSWORD = "throwaway-test-only"
CHECKS = """
[[backup.a.checks]]
type = "min_files"
path = "{data}/photos"
count = 5
[[backup.a.checks]]
type = "sqlite"
path = "{data}/app.db"
min_rows = {{ users = 12 }}
"""


def needs(tool):
    return pytest.mark.skipif(shutil.which(tool) is None, reason=f"{tool} is not installed")


def sh(*cmd, cwd=None):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, cwd=cwd)
    assert p.returncode == 0, f"{cmd}: {p.stderr}{p.stdout}"
    return p.stdout


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("RESTIC_CACHE_DIR", str(tmp_path / "restic-cache"))
    monkeypatch.setenv("BORG_BASE_DIR", str(tmp_path / "borg-base"))
    monkeypatch.setenv("KOPIA_CHECK_FOR_UPDATES", "false")
    (tmp_path / "pw").write_text(PASSWORD + "\n")


def damage(repo: Path, sub: str):
    """Overwrite the middle of the largest data file, as a failing disk would."""
    target = max((p for p in (repo / sub).rglob("*") if p.is_file()), key=lambda p: p.stat().st_size)
    target.chmod(0o600)
    raw = bytearray(target.read_bytes())
    mid = len(raw) // 2
    raw[mid:mid + 512] = os.urandom(512)
    target.write_bytes(raw)


def failed(result):
    assert not result.ok, "a damaged repository must not pass"


# --- restic ---------------------------------------------------------------------------------


@pytest.fixture
def restic_repo(tmp_path, source_tree):
    repo = tmp_path / "restic-repo"
    base = ["restic", "-r", repo, "--password-file", tmp_path / "pw"]
    sh(*base, "init")
    sh(*base, "backup", "--tag", "nightly", source_tree)
    (source_tree / "photos" / "late.jpg").write_bytes(b"added later")
    sh(*base, "backup", "--tag", "other", source_tree)
    return repo


def restic_backup(tmp_path, repo, src, extra="", pw="pw"):
    (d,) = backup_from(f'[backup.a]\nsource="restic"\nrepo="{repo}"\npassword_file="{tmp_path / pw}"\nmax_age_hours=1\n{extra}\n'
                      + CHECKS.format(data=str(src).lstrip("/")), tmp_path)
    return d


@needs("restic")
def test_real_restic_passes(tmp_path, restic_repo, source_tree):
    r = run_test(restic_backup(tmp_path, restic_repo, source_tree))
    assert r.ok, r


@needs("restic")
def test_real_restic_tag_and_include(tmp_path, restic_repo, source_tree):
    extra = f'tag="nightly"\ninclude=["{source_tree}/photos", "{source_tree}/app.db"]'
    r = run_test(restic_backup(tmp_path, restic_repo, source_tree, extra))
    assert r.ok, r


@needs("restic")
def test_real_restic_wrong_password(tmp_path, restic_repo, source_tree):
    (tmp_path / "bad").write_text("nope\n")
    failed(run_test(restic_backup(tmp_path, restic_repo, source_tree, pw="bad")))


@needs("restic")
def test_real_restic_reads_a_read_only_repository(tmp_path, restic_repo, source_tree):
    """Nothing is written to the repository, not even a lock."""
    dirs = [restic_repo, *(p for p in restic_repo.rglob("*") if p.is_dir())]
    for d in dirs:
        d.chmod(0o555)
    try:
        r = run_test(restic_backup(tmp_path, restic_repo, source_tree))
        assert r.ok, r
    finally:
        for d in dirs:
            d.chmod(0o755)
    assert not list((restic_repo / "locks").iterdir())


@needs("restic")
def test_real_restic_damaged_repo(tmp_path, restic_repo, source_tree):
    damage(restic_repo, "data")
    failed(run_test(restic_backup(tmp_path, restic_repo, source_tree)))


# --- borg -----------------------------------------------------------------------------------


@pytest.fixture
def borg_repo(tmp_path, source_tree, monkeypatch):
    repo = tmp_path / "borg-repo"
    monkeypatch.setenv("BORG_PASSPHRASE", PASSWORD)
    sh("borg", "init", "-e", "repokey", repo)
    sh("borg", "create", f"{repo}::first", "src", cwd=source_tree.parent)
    monkeypatch.delenv("BORG_PASSPHRASE")
    return repo


def borg_backup(tmp_path, repo, extra="", pw="pw"):
    (d,) = backup_from(f'[backup.a]\nsource="borg"\nrepo="{repo}"\npassphrase_file="{tmp_path / pw}"\nmax_age_hours=1\n{extra}\n'
                      + CHECKS.format(data="src"), tmp_path)
    return d


@needs("borg")
@pytest.mark.parametrize("tz", ["America/Phoenix", "UTC", "Asia/Kolkata"])
def test_real_borg_passes_in_any_time_zone(tmp_path, borg_repo, tz, monkeypatch):
    """borg prints local times without an offset; reading them as UTC shifts every snapshot's age."""
    import time

    from backup_restore_tester import backends

    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        d = borg_backup(tmp_path, borg_repo)
        r = run_test(d)
        assert r.ok, r
        snap = backends.restore(d, tmp_path / "out").snapshot
        assert abs((datetime.now(timezone.utc) - snap.time).total_seconds()) < 300
    finally:
        monkeypatch.undo()
        time.tzset()


@needs("borg")
def test_real_borg_wrong_passphrase(tmp_path, borg_repo):
    (tmp_path / "bad").write_text("nope\n")
    failed(run_test(borg_backup(tmp_path, borg_repo, pw="bad")))


@needs("borg")
def test_real_borg_damaged_repo(tmp_path, borg_repo):
    damage(borg_repo, "data")
    failed(run_test(borg_backup(tmp_path, borg_repo)))


# --- kopia ----------------------------------------------------------------------------------


@pytest.fixture
def kopia_cfg(tmp_path, source_tree, monkeypatch):
    repo, cfg = tmp_path / "kopia-repo", tmp_path / "kopia.config"
    repo.mkdir()
    monkeypatch.setenv("KOPIA_PASSWORD", PASSWORD)
    sh("kopia", "repository", "create", "filesystem", "--path", repo, "--config-file", cfg,
       "--cache-directory", tmp_path / "kopia-cache", "--no-persist-credentials")
    sh("kopia", "snapshot", "create", source_tree, "--config-file", cfg)
    monkeypatch.delenv("KOPIA_PASSWORD")
    return cfg


def kopia_backup(tmp_path, cfg, pw="pw"):
    (d,) = backup_from(f'[backup.a]\nsource="kopia"\nconfig_file="{cfg}"\npassword_file="{tmp_path / pw}"\nmax_age_hours=1\n'
                      + CHECKS.format(data="."), tmp_path)
    return d


@needs("kopia")
def test_real_kopia_passes(tmp_path, kopia_cfg):
    r = run_test(kopia_backup(tmp_path, kopia_cfg))
    assert r.ok, r


@needs("kopia")
def test_real_kopia_wrong_password(tmp_path, kopia_cfg):
    (tmp_path / "bad").write_text("nope\n")
    failed(run_test(kopia_backup(tmp_path, kopia_cfg, pw="bad")))


@needs("kopia")
def test_real_kopia_damaged_repo(tmp_path, kopia_cfg):
    shutil.rmtree(tmp_path / "kopia-cache")  # a warm local cache would hide the damage
    packs = [p for p in (tmp_path / "kopia-repo" / "p").rglob("*.f")]
    assert packs, "expected kopia pack files to damage"
    for blob in packs:
        raw = blob.read_bytes()
        blob.chmod(0o600)
        blob.write_bytes(raw[:64] + os.urandom(max(0, len(raw) - 64)))
    failed(run_test(kopia_backup(tmp_path, kopia_cfg)))
