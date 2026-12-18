# Contributing

Bug reports, examples it gets wrong and pull requests are all welcome.

## Reporting a problem

Open an issue with the command you ran, what you expected and what happened. Remove repository
URLs, passwords and file names you don't want public.

## Changing the code

You need [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
git clone https://github.com/heetdalsania/backup-restore-tester && cd backup-restore-tester
```

```bash
uv sync && uv run pytest && uv run ruff check
```

- Add a test that fails without your change.
- Keep it free of Python dependencies, and never write to a backup source.
- Add a line to `CHANGELOG.md` if users will notice the change.

For anything large, open an issue first so we can agree on the approach. Contributions are accepted under the Apache-2.0 license.

Tests for restic, Borg, Kopia and Docker run when those programs are installed and are skipped otherwise.
