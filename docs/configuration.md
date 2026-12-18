# Configuration

The config file is TOML with one table per backup. `backup-restore-tester init` writes a commented one, and
`backup-restore-tester validate` checks it without restoring anything. A misspelt or misplaced key is an error, so a typo
can't quietly switch a check off.

Relative paths are resolved against the config file. `[defaults]` sets any backup option for every backup.

## Sources

| `source` | Required | Optional | How it restores |
|---|---|---|---|
| `restic` | `repo` | `password_file`, `host`, `tag`, `include`, `snapshot`, `binary` | `restic restore` |
| `borg` (1.x) | `repo` | `passphrase_file`, `include`, `snapshot`, `binary` | `borg extract` |
| `kopia` | | `password_file`, `config_file`, `snapshot_source`, `snapshot`, `binary` | `kopia restore` |
| `tar`, `zip` | `path` | | the newest archive matching a glob |
| `sqlite` | `path` | | SQLite's online-backup API |
| `dir` | `path` | `latest_child` | a plain copy, for rsync or rclone mirrors |
| `command` | `restore_command` | `snapshot_time_command` | your command, which restores into `{target}` |

The latest snapshot is used unless `snapshot` names one. Repositories can be remote (`ssh://`, `user@host:path`, `sftp:`,
`s3:`, `rest:` and so on). Your SSH keys and cloud credentials must already work without a prompt.

For `tar`, `zip`, `sqlite` and `dir`, the backup's age is the file's modification time.

## Backup options

| Option | Meaning |
|---|---|
| `max_age_hours` | fail if the newest snapshot is older than this |
| `timeout_seconds` | limit for the restore |
| `sandbox` | `tempdir` (default) or `docker`, for `command` checks |
| `docker_image`, `docker_user`, `docker_network`, `docker_binary` | container settings; networking is `none` unless you change it |
| `sandbox_root` | where temporary restores go |
| `keep_sandbox`, `keep_on_failure` | keep the restored files for inspection |
| `allow_empty` | accept a restore that produces no files |
| `min_free_gb` | stop before free disk space falls below this (default 1, 0 turns it off) |
| `on_failure`, `on_success` | shell command to run after the test |

## Checks

Add as many `[[backup.NAME.checks]]` tables as you need. Each takes a `type` and an optional `name`. Paths are relative to
the restored tree and cannot leave it.

| `type` | Options | Passes when |
|---|---|---|
| `file_exists` | `path` or `paths` | every path exists |
| `min_files` | `count`, `path` | the subtree has at least this many files |
| `min_bytes` | `bytes`, `path` | the subtree is at least this large |
| `manifest` | `manifest`, `path`, `sample` | files match SHA-256 hashes taken from the live system |
| `newest_file` | `max_age_hours`, `path` | something in the subtree changed this recently, which catches a job that keeps saving the same old files |
| `postgres`, `mysql` | `path`, `min_rows`, `query`, `expect`, `database`, `image`, `timeout` | the dump loads into a throwaway database with the rows you expect |
| `sqlite` | `path`, `min_rows`, `query`, `expect` | `PRAGMA integrity_check` is ok, tables have enough rows, and the query returns the expected value |
| `command` | `run`, `expect_output`, `timeout` | the command exits 0 and prints the expected text |
| `http` | `url`, `status`, `contains`, `wait_seconds` | a URL answers as expected, for an app a command check started |

Hash the live data right after each backup, then compare a sample at test time:

```bash
backup-restore-tester manifest /srv/photos -o photos.manifest.json
```

## Database dumps

```toml
[[backup.shop.checks]]
type = "postgres"
path = "dumps/shop-*.dump"
min_rows = { orders = 1000, "audit.events" = 1 }
query = "SELECT max(created_at) > now() - interval '3 days' FROM orders"
```

The check starts a database container with no network, streams the dump into it, looks inside and removes it. It needs
Docker. Podman should work with `docker_binary = "podman"`, but is not tested yet. Any of these fails the check:

- the dump is empty, cut off or doesn't load
- it loads but holds no tables
- a table has too few rows
- the query returns false, 0 or nothing, or something other than `expect`

| | `postgres` | `mysql` |
|---|---|---|
| Works with | `pg_dump` plain and custom format, `pg_dumpall` | `mysqldump`, `mariadb-dump` |
| Compressed dumps | gzip, zstd | gzip, zstd |
| Default image | `postgres:18` | `mysql:8.4` or `mariadb:11`, chosen from the dump |
| Not supported | directory format (`pg_dump -Fd`) | |

- **`path`** can be a pattern. The newest match is used.
- **`image`** should be at least as new as the server that made the dump, and include any extensions it uses, for example `postgis/postgis:17-3.5`.
- **`database`** names the one to look in, which matters for `pg_dumpall` and `mysqldump --all-databases`.
- **`timeout`** is 1800 seconds unless you change it, and includes downloading the image the first time.

Roles the dump mentions are created for you, so ownership and grants don't stop the load. The container needs enough disk space
for the dump and the loaded database, inside Docker's own storage, which `min_free_gb` does not watch.
