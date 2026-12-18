# Scheduling and alerts

## cron

```cron
30 4 * * *  cd /etc/backup-restore-tester && backup-restore-tester run >> /var/log/backup-restore-tester.log 2>&1
35 4 * * *  cd /etc/backup-restore-tester && backup-restore-tester metrics -o /var/lib/node_exporter/backup_restore.prom
```

cron has a short `PATH`. If `backup-restore-tester` isn't found, use the full path from `command -v backup-restore-tester`.

## systemd

`/etc/systemd/system/backup-restore-tester.service`:

```ini
[Unit]
Description=Backup restore tests

[Service]
Type=oneshot
WorkingDirectory=/etc/backup-restore-tester
ExecStart=/usr/local/bin/backup-restore-tester run
```

`/etc/systemd/system/backup-restore-tester.timer`:

```ini
[Unit]
Description=Nightly backup restore tests

[Timer]
OnCalendar=04:30
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl enable --now backup-restore-tester.timer
```

Stopping the service mid-test still deletes the restored files.

## When a test fails

`on_failure` takes any shell command. The full result arrives as JSON on stdin, with `$BACKUP_NAME`,
`$BACKUP_SUMMARY` and `$BACKUP_SNAPSHOT` in the environment.

```toml
[defaults]
on_failure = "curl -s -d \"$BACKUP_NAME: $BACKUP_SUMMARY\" https://ntfy.sh/my-private-topic"
```

## When tests stop running

A failure hook can't report a test that never ran. Use `on_success` to ping a monitor that expects to hear from you, such as
[Healthchecks.io](https://healthchecks.io) or Uptime Kuma, or alert on the age of the last success with Prometheus.

```toml
[defaults]
on_success = "curl -fsS https://hc-ping.com/YOUR-ID"
```

With several backups, give each its own address. Otherwise one that passes hides one that stopped.

## Prometheus

`backup-restore-tester metrics` prints node_exporter textfile metrics:

| Metric | Meaning |
|---|---|
| `backup_restore_last_success_timestamp_seconds` | Unix time of the last test that passed |
| `backup_restore_last_run_ok` | 1 if the latest test passed |
| `backup_restore_failing_streak` | failed tests in a row |
| `backup_restore_duration_seconds` | how long the last proven restore took |

```yaml
- alert: BackupNotProven
  expr: time() - backup_restore_last_success_timestamp_seconds > 2 * 86400
```

## Looking back

- `backup-restore-tester status`: last run, result, failing streak and last proven restore for each backup.
- `backup-restore-tester history [BACKUP]`: recent runs with the first failure reason.
- `backup-restore-tester report -o status.html`: the HTML page.
- `backup-restore-tester run --json` and `status --json`: machine-readable results.

History is kept in `~/.local/state/backup-restore-tester/history.db`. Use `--db` to put it elsewhere.
