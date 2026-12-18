from pathlib import Path

from backup_restore_tester.cli import main
from backup_restore_tester.config import load
from backup_restore_tester.report import html_report

ROOT = Path(__file__).parent.parent


def test_demo_passes_one_backup_and_fails_two(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    out = tmp_path / "report.html"
    assert main(["demo", "-o", str(out)]) == 0
    text = capsys.readouterr().out
    assert "[PASS] good-backup" in text and "[FAIL] cut-off-upload" in text and "[FAIL] empty-database" in text
    assert "\033[" not in text  # no colour codes when the output is not a terminal
    assert "2 of 3 backups failed" in out.read_text()
    assert [p.name for p in tmp_path.iterdir()] == ["report.html"]  # the demo cleans up after itself


def test_init_writes_a_valid_file_and_never_overwrites(tmp_path, capsys):
    cfg = tmp_path / "backups.toml"
    assert main(["init", str(cfg)]) == 0
    assert len(load(cfg)) == 4
    cfg.write_text("mine")
    assert main(["init", str(cfg)]) == 2
    assert cfg.read_text() == "mine" and "already exists" in capsys.readouterr().err
    assert main(["init", str(tmp_path / "no" / "dir.toml")]) == 2


def test_packaged_example_matches_the_one_in_the_repository():
    assert (ROOT / "src/backup_restore_tester/example.toml").read_text() == (ROOT / "examples/backups.toml").read_text()


def test_report_headline():
    row = {"backup": "a", "last_run": "2026-01-02T03:04:05+00:00", "last_ok": True, "last_error": None,
           "last_proven": "2026-01-02T03:04:05+00:00", "proven_age_hours": 3.0, "failing_streak": 0}
    assert "Every backup passed its last restore" in html_report([row], [])
    new = {**row, "last_ok": None, "last_proven": None, "proven_age_hours": None}
    assert "1 of 2 backups has never been tested" in html_report([row, new], [])
