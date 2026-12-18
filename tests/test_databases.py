"""The postgres and mysql checks. The last part loads real dumps in real containers and needs Docker."""

import gzip
import io
import os
import shutil
import subprocess
import tarfile

import pytest

from backup_restore_tester.checks import run_check
from backup_restore_tester.config import Check, ConfigError, parse
from backup_restore_tester.databases import _judge, build_script, default_image

PG = "postgres:16-alpine"
MARIA = "mariadb:11"


def check(kind, root, path, **options):
    if kind == "postgres":
        options.setdefault("image", PG)
    return run_check(Check(type=kind, options={"path": path, **options}), root)


def test_configuration_is_validated(tmp_path):
    def backup(**c):
        return parse({"backup": {"a": {"source": "dir", "path": "/x", "checks": [c]}}}, tmp_path)

    backup(type="postgres", path="db.dump", min_rows={"public.orders": 5, "users": 1})
    with pytest.raises(ConfigError, match="not a table name"):
        backup(type="postgres", path="db.dump", min_rows={"orders; DROP TABLE x": 5})
    with pytest.raises(ConfigError, match="min_rows must look like"):
        backup(type="mysql", path="db.sql", min_rows={"orders": "many"})
    with pytest.raises(ConfigError, match="did you mean 'min_rows'"):
        backup(type="mysql", path="db.sql", minrows={"orders": 1})


def test_image_follows_the_program_that_wrote_the_dump():
    assert default_image("mysql", b"-- MySQL dump 10.13  Distrib 8.4.2") == "mysql:8.4"
    assert default_image("mysql", b"-- MySQL dump 10.19  Distrib 10.6.12-MariaDB") == "mariadb:11"


def test_problems_before_the_container_starts(tmp_path):
    (tmp_path / "folder").mkdir()
    for path, message in (("none-*.dump", "no dump found"), ("folder", "is a folder"), ("../x", "no dump found")):
        r = check("postgres", tmp_path, path)
        assert not r.ok and message in r.detail
    (tmp_path / "a.sql").write_text("x")
    r = run_check(Check(type="postgres", options={"path": "a.sql"}), tmp_path, docker_binary="no-such-docker")
    assert not r.ok and "needs Docker or Podman" in r.detail


def test_query_text_is_quoted_for_the_shell():
    c = Check(type="postgres", options={"path": "x", "query": "SELECT 'it''s $(touch /tmp/x)'"})
    assert subprocess.run(["sh", "-n", "-c", build_script(c, "cat")]).returncode == 0


def test_reading_the_result():
    def judge(out, **options):
        return _judge(Check(type="postgres", options=options), "db.dump", subprocess.CompletedProcess([], 0, out, ""))

    assert judge("TABLES 2\nROWS orders 12\n", min_rows={"orders": 10}) == (True, "db.dump loaded, 2 tables, orders=12")
    assert judge("TABLES 2\nROWS orders 3\n", min_rows={"orders": 10}) == (False, "orders: 3 rows (need ≥ 10)")
    assert not judge("TABLES 2\nQUERY f\n", query="q")[0]
    assert judge("TABLES 2\nQUERY 2 rows\n", query="q", expect="2 rows")[0]
    assert not judge("")[0]  # a container that says nothing has not proven anything


# --- real containers -----------------------------------------------------------------------


def docker_works() -> bool:
    return bool(shutil.which("docker")) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


needs_docker = pytest.mark.skipif(not docker_works(), reason="Docker is not running")


def collect(image: str, script: str, folder):
    """Run a script that leaves files in /out, and copy them here."""
    out = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "/bin/sh", image, "-c",
                          f"mkdir /out; {{ {script}\n}} >&2 && tar -C /out -cf - ."], capture_output=True)
    assert out.returncode == 0, out.stderr.decode()[-2000:]
    with tarfile.open(fileobj=io.BytesIO(out.stdout)) as t:
        t.extractall(folder, filter="data")
    return folder


@pytest.fixture(scope="module")
def pg_dumps(tmp_path_factory):
    script = r"""
set -e
export PGDATA=/tmp/d PGUSER=postgres PGHOST=/tmp
mkdir /tmp/d && chown postgres /tmp/d
su postgres -s /bin/sh -c "initdb -D /tmp/d -U postgres --auth=trust && pg_ctl -D /tmp/d -w -o '-c unix_socket_directories=/tmp' -l /tmp/l start"
psql -c 'CREATE ROLE "App Owner"' -c 'CREATE ROLE reader' -c 'CREATE DATABASE "my-app"'
psql -d my-app -c 'CREATE SCHEMA shop' -c 'CREATE TABLE shop.orders AS SELECT generate_series(1, 120) AS id' \
  -c 'CREATE TABLE users (id int, "Name" text)' -c "INSERT INTO users VALUES (1, 'a'), (2, 'b')" \
  -c 'ALTER TABLE users OWNER TO "App Owner"' -c 'GRANT SELECT ON users TO reader' \
  -c 'ALTER DEFAULT PRIVILEGES FOR ROLE "App Owner" GRANT SELECT ON TABLES TO reader'
pg_dump my-app -f /out/plain.sql
pg_dump my-app | gzip > /out/plain.sql.gz
pg_dump -Fc my-app -f /out/custom.dump
pg_dump -C my-app -f /out/create.sql
pg_dumpall -f /out/cluster.sql
pg_dump --schema-only my-app -f /out/schema.sql
createdb nothing && pg_dump nothing -f /out/nothing.sql
"""
    return collect(PG, script, tmp_path_factory.mktemp("pg"))


@needs_docker
@pytest.mark.parametrize("name", ["plain.sql", "plain.sql.gz", "custom.dump", "create.sql", "cluster.sql"])
def test_postgres_dumps_of_every_kind_load(pg_dumps, name):
    extra = {"database": "my-app"} if name == "cluster.sql" else {}
    r = check("postgres", pg_dumps, name, min_rows={"shop.orders": 100, "users": 2}, query='SELECT max("Name") FROM users', expect="b", **extra)
    assert r.ok, r.detail
    assert "shop.orders=120" in r.detail and "2 tables" in r.detail


@needs_docker
def test_postgres_bad_dumps_fail_with_a_reason(pg_dumps, tmp_path):
    assert "shop.orders: 0 rows" in check("postgres", pg_dumps, "schema.sql", min_rows={"shop.orders": 100}).detail
    assert "holds no tables" in check("postgres", pg_dumps, "nothing.sql").detail
    assert "does not exist" in check("postgres", pg_dumps, "plain.sql", min_rows={"missing": 1}).detail
    for name in ("plain.sql", "plain.sql.gz", "custom.dump"):
        data = (pg_dumps / name).read_bytes()
        (tmp_path / name).write_bytes(data[: len(data) * 2 // 3])
        r = check("postgres", tmp_path, name)
        assert not r.ok, f"{name} cut to two thirds was accepted: {r.detail}"
    (tmp_path / "zero.sql").write_bytes(b"")
    assert "the dump is empty" in check("postgres", tmp_path, "zero.sql").detail
    (tmp_path / "zero.sql.gz").write_bytes(gzip.compress(b""))
    assert "the dump is empty" in check("postgres", tmp_path, "zero.sql.gz").detail


@needs_docker
def test_a_pattern_picks_the_newest_dump(pg_dumps, tmp_path):
    shutil.copy(pg_dumps / "plain.sql", tmp_path / "app-1.sql")
    shutil.copy(pg_dumps / "nothing.sql", tmp_path / "app-2.sql")
    os.utime(tmp_path / "app-1.sql", (1_000_000, 1_000_000))
    assert "app-2.sql" in check("postgres", tmp_path, "app-*.sql").detail


@needs_docker
def test_a_timed_out_check_leaves_no_container(pg_dumps):
    r = check("postgres", pg_dumps, "plain.sql", query="SELECT pg_sleep(60)", timeout=8)
    assert not r.ok and "timed out" in r.detail
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "name=backup-restore-tester-"], capture_output=True, text=True).stdout
    assert left == ""


MYSQL_SETUP = r"""
until $C -uroot -S /tmp/s -e 'SELECT 1' 2>/dev/null; do sleep 0.3; done
set -e
$C -uroot -S /tmp/s -e "CREATE DATABASE app; USE app; CREATE TABLE orders (id INT PRIMARY KEY AUTO_INCREMENT, note TEXT);
INSERT INTO orders (note) VALUES ('a'), ('b'), ('caf\xc3\xa9'); CREATE VIEW v AS SELECT * FROM orders; CREATE DATABASE hollow"
$D -uroot -S /tmp/s app > /out/one.sql
$D -uroot -S /tmp/s app | gzip > /out/one.sql.gz
$D -uroot -S /tmp/s --databases app > /out/named.sql
$D -uroot -S /tmp/s hollow > /out/hollow.sql
"""
MYSQL_START = {
    MARIA: "mariadb-install-db --user=mysql --datadir=/tmp/d --auth-root-authentication-method=normal; mariadbd --no-defaults --user=mysql "
           "--datadir=/tmp/d --skip-networking --socket=/tmp/s & C=mariadb; D=mariadb-dump",
    "mysql:8.4": "mkdir /tmp/d; chown mysql /tmp/d; mysqld --no-defaults --initialize-insecure --user=mysql --datadir=/tmp/d; mysqld --no-defaults "
                 "--user=mysql --datadir=/tmp/d --skip-networking --mysqlx=OFF --socket=/tmp/s & C=mysql; D=mysqldump",
}


@needs_docker
@pytest.mark.parametrize("image", list(MYSQL_START))
def test_mysql_and_mariadb_dumps(image, tmp_path):
    collect(image, MYSQL_START[image] + MYSQL_SETUP, tmp_path)
    for name in ("one.sql", "one.sql.gz", "named.sql"):  # the image is chosen from the dump itself
        r = check("mysql", tmp_path, name, min_rows={"orders": 3}, query="SELECT COUNT(*) FROM v", expect=3)
        assert r.ok, f"{name}: {r.detail}"
    assert "holds no tables" in check("mysql", tmp_path, "hollow.sql").detail
    assert "orders: 3 rows" in check("mysql", tmp_path, "one.sql", min_rows={"orders": 4}).detail
    data = (tmp_path / "one.sql").read_bytes()
    (tmp_path / "cut.sql").write_bytes(data[: len(data) // 2])
    assert "cut off" in check("mysql", tmp_path, "cut.sql").detail
