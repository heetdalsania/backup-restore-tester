# Configuration

A drill file is TOML with one table per backup. `restore-drill init` writes a commented one, and
`restore-drill validate` checks it without restoring anything. A misspelt or misplaced key is an error, so a typo
can't quietly switch a check off.

Relative paths are resolved against the drill file. `[defaults]` sets any drill option for every drill.

## Sources

| `source` | Required | Optional | How it restores |
|---|---|---|---|
| `restic` | `repo` | `password_file`, `host`, `tag`, `include`, `snapshot`, `binary` | `restic restore` |
| `borg` | `repo` | `passphrase_file`, `include`, `snapshot`, `binary` | `borg extract` |
| `kopia` | | `password_file`, `config_file`, `snapshot_source`, `snapshot`, `binary` | `kopia restore` |
| `tar`, `zip` | `path` | | the newest archive matching a glob |
| `sqlite` | `path` | | SQLite's online-backup API |
| `dir` | `path` | `latest_child` | a plain copy, for rsync or rclone mirrors |
| `command` | `restore_command` | `snapshot_time_command` | your command, which restores into `{target}` |

The latest snapshot is used unless `snapshot` names one. Repositories can be remote (`ssh://`, `user@host:path`, `sftp:`,
`s3:`, `rest:` and so on). Your SSH keys and cloud credentials must already work without a prompt.

For `tar`, `zip`, `sqlite` and `dir`, the backup's age is the file's modification time.

## Drill options

| Option | Meaning |
|---|---|
| `max_age_hours` | fail if the newest snapshot is older than this |
| `timeout_seconds` | limit for the restore |
| `sandbox` | `tempdir` (default) or `docker`, for `command` checks |
| `docker_image`, `docker_user`, `docker_network`, `docker_binary` | container settings; networking is `none` unless you change it |
| `sandbox_root` | where temporary restores go |
| `keep_sandbox`, `keep_on_failure` | keep the restored files for inspection |
| `allow_empty` | accept a restore that produces no files |
| `on_failure` | shell command to run when the drill fails |

## Checks

Add as many `[[drill.NAME.checks]]` tables as you need. Each takes a `type` and an optional `name`. Paths are relative to
the restored tree and cannot leave it.

| `type` | Options | Passes when |
|---|---|---|
| `file_exists` | `path` or `paths` | every path exists |
| `min_files` | `count`, `path` | the subtree has at least this many files |
| `min_bytes` | `bytes`, `path` | the subtree is at least this large |
| `manifest` | `manifest`, `path`, `sample` | files match SHA-256 hashes taken from the live system |
| `sqlite` | `path`, `min_rows`, `query`, `expect` | `PRAGMA integrity_check` is ok, tables have enough rows, and the query returns the expected value |
| `command` | `run`, `expect_output`, `timeout` | the command exits 0 and prints the expected text |
| `http` | `url`, `status`, `contains`, `wait_seconds` | a URL answers as expected, for an app a command check started |

Hash the live data right after each backup, then compare a sample at drill time:

```bash
restore-drill manifest /srv/photos -o photos.manifest.json
```

## Loading a Postgres dump

`examples/drills.toml` has a complete drill that loads a dump into a throwaway container and counts rows.
Set `docker_user = "postgres"`, because `initdb` refuses to run as root.
