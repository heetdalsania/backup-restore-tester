# restore-drill

**Prove your backups restore.** `restore-drill` restores a real backup into a throwaway
directory on a schedule, checks that the data is actually usable, and records when each backup
was last *proven* restorable.

`restic check`, `borg check` and `kopia snapshot verify` confirm that the repository is intact.
They don't tell you whether last night's snapshot holds a database that opens, the 40,000
photos you expect, or the file you'll need at 2 a.m. A restore drill does.

It is free, local and needs nothing beyond the Python 3.11+ standard library. There's no
account and no telemetry, and it touches the network only when a check asks it to.

## What it does

1. Picks the snapshot to test (the latest by default, or a named one).
2. Restores it into a fresh temporary sandbox. The backup source is only read.
3. Fails if the newest snapshot is older than `max_age_hours`.
4. Runs your checks against the restored tree.
5. Deletes the sandbox, records the result in a local SQLite history and runs `on_failure` if anything failed.

| Source | How it restores |
|---|---|
| `restic`, `borg`, `kopia` | through their own CLIs (`snapshots`/`list`, then `restore`/`extract`) |
| `tar`, `zip` | the newest archive matching a glob; path-traversal entries are rejected |
| `sqlite` | copies the database with SQLite's online-backup API |
| `dir` | a plain copy (rsync/rclone mirrors, NAS snapshots) |
| `command` | any shell command that restores into `{target}` |

| Check | Passes when |
|---|---|
| `file_exists` | every listed path exists |
| `min_files`, `min_bytes` | the subtree has at least this many files or bytes |
| `manifest` | files match SHA-256 hashes taken from the live system (optionally a sample) |
| `sqlite` | `PRAGMA integrity_check` is ok, tables meet minimum row counts, and a query returns the expected value |
| `command` | a shell command exits 0, optionally printing expected text. With `sandbox = "docker"` it runs in a container with `--network none` |
| `http` | a URL answers with the expected status and body text (for an app started by a command check) |

## Quick start

```bash
uv tool install git+https://github.com/heetdalsania/restore-drill
```

```bash
curl -o drills.toml https://raw.githubusercontent.com/heetdalsania/restore-drill/main/examples/drills.toml
```

Edit the paths, then:

```bash
restore-drill validate && restore-drill run && restore-drill status
```

```text
[PASS] app  (0.0s)
  snapshot src, 0.0 h old: restored 7 files, 10.0 KB
  ✓ freshness: newest snapshot is 0.0 h old (limit 26 h)
  ✓ min_files photos: 5 files (need ≥ 5)
  ✓ sqlite app.db: integrity ok, users=12
```

`run` exits with status 1 if any drill fails, so it works directly under cron or a systemd timer:

```cron
30 4 * * *  cd /etc/restore-drill && restore-drill run >> /var/log/restore-drill.log 2>&1
35 4 * * *  cd /etc/restore-drill && restore-drill metrics -o /var/lib/node_exporter/restore_drill.prom
```

A misspelt or misplaced key in the drill file is an error, so a typo can't quietly switch a check off. Repositories can be
remote (`ssh://`, `user@host:path`, `sftp:`, `s3:`, `rest:` and so on); your SSH keys and cloud credentials must already work
without a prompt. For `tar`, `zip`, `sqlite` and `dir`, the backup's age is the file's modification time.

## Reporting

- `restore-drill status` shows each drill's last run, result, failing streak and last proven restore.
- `restore-drill history [DRILL]` lists recent runs with the first failure reason.
- `restore-drill report -o status.html` writes a static HTML page.
- `restore-drill metrics` prints Prometheus textfile metrics. Alert on
  `time() - restore_drill_last_success_timestamp_seconds > 2*86400`.
- `on_failure` takes any shell command. It gets the full result as JSON on stdin, and
  `$DRILL_NAME`, `$DRILL_SUMMARY` and `$DRILL_SNAPSHOT` in its environment.

History is kept in `~/.local/state/restore-drill/history.db`. Use `--db` to put it elsewhere.

## Sandbox and safety

- Each drill restores into a new `mkdtemp` directory (under `sandbox_root` if set), deleted afterwards.
  Set `keep_sandbox` or `keep_on_failure` to `true` to inspect it.
- A restore needs as much free disk space as the data being restored. Use `include` to drill a subset.
- With `sandbox = "docker"`, `command` checks run inside a container (`docker_image`), with the restored tree at `/restore` and networking off.
  It runs as the image's default user unless `docker_user` is set (Postgres, for one, refuses to run as root).
- On a Mac, Docker can only see folders shared with its VM. Colima shares just your home folder, so set
  `sandbox_root` to a folder inside it, or the container will see an empty `/restore`.
- A check that times out is killed along with everything it started, containers included. If a sandbox can't be
  deleted, the result says so and gives its path.
- The drill file runs shell commands as you. Treat it like a crontab: only run ones you trust.
- Check paths cannot escape the restore root. Tar extraction uses Python's `data` filter, and zip entries are validated.

## Status

v0.1, early. Tested on macOS and Linux with Python 3.11 to 3.14. The tests cover every source, check and report,
plus the CLI. Restic, Borg and Kopia are also tested for real: each one backs up to a throwaway repository,
restores, and must fail on a wrong password and on a damaged repository. The Docker sandbox is tested against a
real Docker engine. Tests for a program that isn't installed are skipped. Windows is not supported.

## Development

```bash
uv sync && uv run pytest
```

Apache-2.0.
