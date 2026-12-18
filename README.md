<p align="center"><img src="docs/assets/mark.svg" width="72" alt=""></p>
<h1 align="center">backup-restore-tester</h1>
<p align="center"><b>Test that your backups actually restore, before the day you need them.</b></p>
<p align="center">
  <a href="https://github.com/heetdalsania/backup-restore-tester/actions/workflows/ci.yml"><img src="https://github.com/heetdalsania/backup-restore-tester/actions/workflows/ci.yml/badge.svg" alt="Tests"></a>
  <img src="https://img.shields.io/badge/python-3.11%20to%203.14-3776ab" alt="Python 3.11 to 3.14">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-555" alt="Apache-2.0 license"></a>
  <img src="https://img.shields.io/badge/status-beta-b7791f" alt="Beta">
</p>
<p align="center"><a href="#quick-start">Quick start</a> · <a href="docs/configuration.md">Configuration</a> · <a href="docs/scheduling.md">Scheduling and alerts</a> · <a href="docs/safety.md">Safety</a> · <a href="CHANGELOG.md">Changelog</a></p>

backup-restore-tester does automatic backup restore testing. On a schedule, it restores your latest backup into a throwaway folder,
checks that the data is usable, loads your database dumps, and keeps a record of when each backup was last *proven* to restore. It works with restic, Borg,
Kopia, plain archives or any command you already use.

![Status page showing four backups with 30 days of restore test history; one Borg backup has failed three runs in a row](docs/assets/report.png)

*The status page, with example data. One HTML file, no server.*

## Try it in ten seconds

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, nothing else to set up:

```bash
uvx --from git+https://github.com/heetdalsania/backup-restore-tester backup-restore-tester demo
```

It builds three small backups, two of them broken in ways that are easy to miss, and tests them:

```text
[PASS] good-backup  (0.0s)
  snapshot good.tar.gz, 0.0 h old: restored 25 files, 104.0 KB in 0.0 s
  ✓ freshness: newest snapshot is 0.0 h old (limit 26 h)
  ✓ min_files app/photos: 24 files (need ≥ 20)
  ✓ sqlite app/app.db: integrity ok, users=12

[FAIL] cut-off-upload  (0.0s)
  error: restore failed: could not extract cut-off.tar.gz: EOFError: Compressed file ended before the end-of-stream marker was reached

[FAIL] empty-database  (0.0s)
  snapshot empty-db.tar.gz, 0.0 h old: restored 25 files, 104.0 KB in 0.0 s
  ✗ sqlite app/app.db: users: 0 rows (need ≥ 10)
```

## Why test restores

`restic check`, `borg check` and `kopia snapshot verify` confirm that the repository is intact. They can't tell you
that last night's dump was empty, that a folder was left out, or that the newest snapshot is nine days old.

| Question | Repository check | backup-restore-tester |
|---|:---:|:---:|
| Is the repository undamaged? | ✓ | only the parts it restores |
| Does a restore finish with the password and tools you have? | | ✓ |
| Is the newest snapshot recent enough? | | ✓ |
| Does the database load, with the rows you expect? | | ✓ |
| How long does a restore take? | | ✓ |
| Do the files match the live system? | | ✓ |
| When did it last work? | | ✓ |

Keep running repository checks as well. They read data a restore test may not touch.

## Quick start

```bash
uv tool install git+https://github.com/heetdalsania/backup-restore-tester
```

```bash
backup-restore-tester init
```

That writes a commented `backups.toml`. An entry can be this short:

```toml
[backup.shop]
source = "restic"
repo = "/mnt/backup/restic"
password_file = "~/.config/restic/password"
max_age_hours = 26

[[backup.shop.checks]]
type = "postgres"
path = "srv/shop/dumps/*.dump"
min_rows = { orders = 1000 }
```

```bash
backup-restore-tester validate && backup-restore-tester run && backup-restore-tester status
```

`run` exits with status 1 if any backup fails, so it works as it is under cron, systemd or CI.

## What it supports

| | |
|---|---|
| **Sources** | restic, Borg 1.x, Kopia, tar, zip, SQLite, plain folders, any shell command |
| **Databases** | Postgres, MySQL and MariaDB dumps loaded into a throwaway container; SQLite checked directly |
| **Other checks** | files exist, file count, size, newest file, SHA-256 comparison with the live system, shell command, HTTP |
| **Safeguards** | never writes to a restic repository, stops before the disk fills, always deletes what it restored |
| **Isolation** | a temporary folder, or a Docker container with networking off |
| **Reporting** | terminal, HTML page, JSON, Prometheus metrics, and hooks for ntfy, Healthchecks.io, email or chat |

There are no Python dependencies, no account and no telemetry. The network is used only to reach your repository or when a check asks for it.

## Documentation

- [Configuration](docs/configuration.md): every source, check and option.
- [Scheduling and alerts](docs/scheduling.md): cron, systemd, launchd, Prometheus, failure hooks.
- [Safety](docs/safety.md): what a test touches, cleanup, disk space and Docker.

## Project status

Beta, version 0.1. Tests run on macOS and Linux with Python 3.11 to 3.14, against real restic, Borg and Kopia repositories
and real Postgres, MySQL and MariaDB dumps. Windows is not supported. [Bug reports and pull requests](CONTRIBUTING.md) are welcome.

## Similar tools

[Restorable](https://github.com/restorable-dev/restorable) also tests restic backups by restoring them. It is a single Go program, writes its own
configuration from what it finds in the backup, and can start your real app against the restored data. Choose backup-restore-tester for Borg, Kopia,
archives or custom restore commands, or for a history of proven restores with a status page and metrics.

Licensed under [Apache-2.0](LICENSE). Not affiliated with the restic, Borg or Kopia projects.
