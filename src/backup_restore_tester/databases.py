"""The `postgres` and `mysql` checks: load a dump from the backup into a throwaway database and look inside it.

The dump is streamed to the container on stdin. Nothing is mounted, so file ownership and which folders Docker
can see do not matter, and the container has no network. Everything disappears with the container.
"""

from __future__ import annotations

import glob
import gzip
import shlex
import subprocess
import uuid
from pathlib import Path

from .config import Check
from .proc import run_group

GZIP, ZSTD = b"\x1f\x8b", b"\x28\xb5\x2f\xfd"

POSTGRES = r"""
export PGDATA=/tmp/pgdata PGUSER=postgres PGOPTIONS='--client-min-messages=warning'
as_pg() { su postgres -s /bin/sh -c "PATH='$PATH' $*"; }
mkdir -p $PGDATA && chown postgres $PGDATA
as_pg initdb -D $PGDATA -U postgres --auth=trust -E UTF8 >/tmp/log 2>&1 || die "the test server could not be created: $(tail -n 2 /tmp/log)"
as_pg "pg_ctl -D $PGDATA -l /tmp/server.log -w -o '-c listen_addresses= -c unix_socket_directories=/tmp -c fsync=off' start" >/tmp/log 2>&1 \
  || die "the test server did not start: $(tail -n 2 /tmp/server.log)"
export PGHOST=/tmp
sql() { psql -X -q -A -t -v ON_ERROR_STOP=1 "$@"; }
target=restore
if [ "$(head -c 5 /tmp/dump)" = PGDMP ]; then
  createdb restore
  pg_restore --no-owner --no-acl --exit-on-error -d restore /tmp/dump 2>/tmp/log || die "the dump did not load: $(why)"
else
  cluster=
  if head -c 2000 /tmp/dump | grep -q '^-- PostgreSQL database cluster dump'; then cluster=1; fi
  if head -c 2000 /tmp/dump | grep -q '^-- PostgreSQL database'; then
    tail -c 2000 /tmp/dump | grep -q '^-- PostgreSQL database.* dump complete' || die "the dump is cut off: its closing line is missing"
  fi
  if [ -n "$cluster" ]; then
    sed -i '/^CREATE ROLE postgres;$/d' /tmp/dump
    target=postgres
  else
    createdb restore
    # The dump names roles that live outside it. Create them, so ownership and grants do not stop the load.
    sed -n -e 's/^ALTER .* OWNER TO \(.*\);$/\1/p' -e 's/^GRANT .* TO \([^;]*\);$/\1/p' -e 's/^REVOKE .* FROM \([^;]*\);$/\1/p' \
      -e 's/^ALTER DEFAULT PRIVILEGES FOR ROLE \([^ ]*\) .*$/\1/p' /tmp/dump | sort -u | grep -viE '^(postgres|public)$' | while read -r role; do
      psql -X -q -c "CREATE ROLE $role" postgres >/dev/null 2>&1 || true
    done
    named=$(sed -n 's/^CREATE DATABASE "\{0,1\}\([^"]*\)"\{0,1\} WITH .*$/\1/p' /tmp/dump | tail -n 1)
    target=${named:-restore}
  fi
  sql -d "$([ -n "$cluster" ] && echo postgres || echo restore)" -f /tmp/dump >/dev/null 2>/tmp/log || die "the dump did not load: $(why)"
fi
target=${DATABASE:-$target}
ask() { sql -d "$target" -c "$1" 2>/tmp/log || die "$(why)"; }
tables=$(ask "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema')") || exit 1
"""

MYSQL = r"""
if command -v mariadbd >/dev/null; then client=mariadb; else client=mysql; fi
mkdir -p /tmp/data && chown mysql /tmp/data
if [ $client = mariadb ]; then
  mariadb-install-db --datadir=/tmp/data --user=mysql --auth-root-authentication-method=normal --skip-test-db >/tmp/log 2>&1 || die "the test server could not be created: $(tail -n 2 /tmp/log)"
  mariadbd --no-defaults --user=mysql --datadir=/tmp/data --skip-networking --socket=/tmp/db.sock --pid-file=/tmp/db.pid >/tmp/server.log 2>&1 &
else
  mysqld --no-defaults --initialize-insecure --user=mysql --datadir=/tmp/data >/tmp/log 2>&1 || die "the test server could not be created: $(tail -n 2 /tmp/log)"
  mysqld --no-defaults --user=mysql --datadir=/tmp/data --skip-networking --mysqlx=OFF --socket=/tmp/db.sock --pid-file=/tmp/db.pid >/tmp/server.log 2>&1 &
fi
server=$!
sql() { $client --no-defaults -uroot -S /tmp/db.sock --default-character-set=utf8mb4 -N -B "$@"; }
until sql -e 'SELECT 1' >/dev/null 2>&1; do kill -0 $server 2>/dev/null || die "the test server did not start: $(tail -n 2 /tmp/server.log)"; sleep 0.3; done
if head -c 2000 /tmp/dump | grep -qE '^-- (MySQL|MariaDB) dump'; then
  tail -c 2000 /tmp/dump | grep -q '^-- Dump completed' || die "the dump is cut off: its closing line is missing"
fi
sql -e 'CREATE DATABASE `restore`'
sql restore < /tmp/dump >/dev/null 2>/tmp/log || die "the dump did not load: $(why)"
named=$(sed -n 's/^USE `\(.*\)`;$/\1/p' /tmp/dump | tail -n 1)
target=${DATABASE:-${named:-restore}}
ask() { sql "$target" -e "$1" 2>/tmp/log || die "$(why)"; }
tables=$(ask "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE'") || exit 1
"""

COMMON = r"""
set -u
why() { grep -m 1 ERROR /tmp/log || tail -n 2 /tmp/log; }
die() { printf 'FAILED %s\n' "$*" | tr '\n' ' '; echo; exit 1; }
"""


def _find(c: Check, root: Path) -> Path:
    rel = c.options["path"]
    base = root.resolve()
    direct = (base / rel).resolve()
    found = [direct] if direct.exists() else [Path(p).resolve() for p in glob.glob(str(Path(glob.escape(str(base))) / rel), recursive=True)]
    found = [p for p in found if p.is_relative_to(base)]
    if not found:
        raise ValueError(f"no dump found at {rel}")
    files = [p for p in found if p.is_file()]
    if not files:
        raise ValueError(f"{rel} is a folder; only single-file dumps are supported (for pg_dump -Fd, use a command check)")
    return max(files, key=lambda p: p.stat().st_mtime)


def _head(p: Path) -> tuple[bytes, str]:
    """The first bytes of the dump, decompressed where possible, and the command that decompresses it."""
    with open(p, "rb") as f:
        raw = f.read(2000)
    if raw.startswith(GZIP):
        try:
            with gzip.open(p) as z:
                return z.read(2000), "gzip -dc"
        except (OSError, EOFError):
            return b"", "gzip -dc"
    return raw, "zstd -dc" if raw.startswith(ZSTD) else "cat"


def default_image(kind: str, head: bytes) -> str:
    if kind == "postgres":
        return "postgres:18"
    return "mariadb:11" if b"MariaDB" in head else "mysql:8.4"


def _quote(table: str, mark: str) -> str:
    return ".".join(f"{mark}{part}{mark}" for part in table.split("."))


def build_script(c: Check, decompress: str) -> str:
    kind, mark = c.type, '"' if c.type == "postgres" else "`"
    lines = [COMMON, f"DATABASE={shlex.quote(c.options.get('database', ''))}",
             f'{decompress} > /tmp/dump 2>/tmp/log || die "the dump could not be read: $(tail -n 2 /tmp/log)"',
             '[ -s /tmp/dump ] || die "the dump is empty"',
             POSTGRES if kind == "postgres" else MYSQL,
             '[ "$tables" -gt 0 ] || die "the dump loaded but holds no tables in database $target"', 'echo "TABLES $tables"']
    for table in c.options.get("min_rows") or {}:
        lines.append(f"rows=$(ask {shlex.quote(f'SELECT COUNT(*) FROM {_quote(table, mark)}')}) || {{ echo \"$rows\"; exit 1; }}; echo \"ROWS {table} $rows\"")
    if c.options.get("query"):
        lines.append(f"answer=$(ask {shlex.quote(c.options['query'])}) || {{ echo \"$answer\"; exit 1; }}; printf 'QUERY %s\\n' \"$answer\"")
    # `ask` runs in a subshell, so its message has to be printed by the caller.
    return "\n".join(lines).replace("|| exit 1\n", '|| { echo "$tables"; exit 1; }\n')


def check_database(c: Check, root: Path, binary: str = "docker") -> tuple[bool, str]:
    dump = _find(c, root)
    head, decompress = _head(dump)
    image = c.options.get("image") or default_image(c.type, head)
    timeout = int(c.options.get("timeout", 1800))
    container = f"backup-restore-tester-{uuid.uuid4().hex[:12]}"
    cmd = [binary, "run", "--rm", "-i", "--name", container, "--network", "none", "--user", "0", "--entrypoint", "/bin/sh",
           image, "-c", build_script(c, decompress)]
    try:
        with open(dump, "rb") as f:
            proc = run_group(cmd, timeout=timeout, stdin=f)
    except FileNotFoundError:
        return False, f"{binary} not found; the {c.type} check needs Docker or Podman"
    except BaseException as e:
        try:
            run_group([binary, "rm", "-f", container], timeout=60)
        except (subprocess.TimeoutExpired, OSError):
            pass
        if not isinstance(e, subprocess.TimeoutExpired):
            raise
        return False, f"timed out after {timeout}s"
    return _judge(c, dump.name, proc)


def _judge(c: Check, name: str, proc: subprocess.CompletedProcess) -> tuple[bool, str]:
    out = proc.stdout.splitlines()
    failed = next((ln[7:].strip() for ln in out if ln.startswith("FAILED ")), None)
    tables = next((ln[7:] for ln in out if ln.startswith("TABLES ")), None)
    if failed or proc.returncode != 0 or tables is None:
        tail = (proc.stderr.strip().splitlines() or ["no output"])[-1]
        return False, f"{name}: {failed or f'container exited {proc.returncode}: {tail}'}"
    notes = [f"{name} loaded, {tables} table{'' if tables == '1' else 's'}"]
    rows = dict(ln.split(" ")[1:3] for ln in out if ln.startswith("ROWS "))
    for table, minimum in (c.options.get("min_rows") or {}).items():
        n = int(rows[table])
        if n < int(minimum):
            return False, f"{table}: {n} rows (need ≥ {minimum})"
        notes.append(f"{table}={n}")
    if c.options.get("query"):
        value = next((ln[6:] for ln in out if ln.startswith("QUERY ")), "")
        expect = c.options.get("expect")
        if expect is not None and value != str(expect):
            return False, f"query returned {value!r}, expected {str(expect)!r}"
        if expect is None and value.lower() in ("", "0", "f", "false", "null"):
            return False, f"query returned {value!r}"
        notes.append(f"query={value!r}")
    return True, ", ".join(notes)
