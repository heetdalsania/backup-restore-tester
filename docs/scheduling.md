# Scheduling and alerts

## cron

```cron
30 4 * * *  cd /etc/restore-drill && restore-drill run >> /var/log/restore-drill.log 2>&1
35 4 * * *  cd /etc/restore-drill && restore-drill metrics -o /var/lib/node_exporter/restore_drill.prom
```

cron has a short `PATH`. If `restore-drill` isn't found, use the full path from `command -v restore-drill`.

## systemd

`/etc/systemd/system/restore-drill.service`:

```ini
[Unit]
Description=Restore drills

[Service]
Type=oneshot
WorkingDirectory=/etc/restore-drill
ExecStart=/usr/local/bin/restore-drill run
```

`/etc/systemd/system/restore-drill.timer`:

```ini
[Unit]
Description=Nightly restore drills

[Timer]
OnCalendar=04:30
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl enable --now restore-drill.timer
```

Stopping the service mid-drill still deletes the restored files.

## When a drill fails

`on_failure` takes any shell command. The full result arrives as JSON on stdin, with `$DRILL_NAME`,
`$DRILL_SUMMARY` and `$DRILL_SNAPSHOT` in the environment.

```toml
[defaults]
on_failure = "curl -s -d \"$DRILL_NAME: $DRILL_SUMMARY\" https://ntfy.sh/my-private-topic"
```

## When drills stop running

A failure hook can't report a drill that never ran. Use `on_success` to ping a monitor that expects to hear from you, such as
[Healthchecks.io](https://healthchecks.io) or Uptime Kuma, or alert on the age of the last success with Prometheus.

```toml
[defaults]
on_success = "curl -fsS https://hc-ping.com/YOUR-ID"
```

With several drills, give each its own address. Otherwise one that passes hides one that stopped.

## Prometheus

`restore-drill metrics` prints node_exporter textfile metrics:

| Metric | Meaning |
|---|---|
| `restore_drill_last_success_timestamp_seconds` | Unix time of the last drill that passed |
| `restore_drill_last_run_ok` | 1 if the latest drill passed |
| `restore_drill_failing_streak` | failed drills in a row |
| `restore_drill_restore_seconds` | how long the last proven restore took |

```yaml
- alert: BackupNotProven
  expr: time() - restore_drill_last_success_timestamp_seconds > 2 * 86400
```

## Looking back

- `restore-drill status`: last run, result, failing streak and last proven restore for each drill.
- `restore-drill history [DRILL]`: recent runs with the first failure reason.
- `restore-drill report -o status.html`: the HTML page.
- `restore-drill run --json` and `status --json`: machine-readable results.

History is kept in `~/.local/state/restore-drill/history.db`. Use `--db` to put it elsewhere.
