# Changelog

## 0.1.0 (2026-12-18)

First release.

- Restores from restic, Borg, Kopia, tar, zip, SQLite, plain directories or any command, into a throwaway sandbox.
- Loads Postgres, MySQL and MariaDB dumps into a throwaway container and checks row counts or a query.
- Other checks: files exist, file count, size, newest file, SHA-256 manifest, SQLite, shell command, HTTP.
- Never writes to a restic repository, not even a lock, and stops before a restore fills the disk.
- Measures how long each restore takes.
- Optional Docker sandbox for command checks, with networking off.
- Local history, status, HTML report, Prometheus metrics, and hooks for failure and success.
- `demo` tests three made-up backups with no setup, and `init` writes a commented config file.
- The HTML status page shows 30 runs of history per backup, in light and dark.
