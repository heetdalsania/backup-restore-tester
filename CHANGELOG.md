# Changelog

## 0.1.0 (unreleased)

First release.

- Restores from restic, Borg, Kopia, tar, zip, SQLite, plain directories or any command, into a throwaway sandbox.
- Seven checks: files exist, file count, size, SHA-256 manifest, SQLite, shell command, HTTP.
- Optional Docker sandbox for command checks, with networking off.
- Local history, status, HTML report, Prometheus metrics and a failure hook.
