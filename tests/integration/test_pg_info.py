# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The largest tables that `pg.sh info` lists, on a real server."""

import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path
from subprocess import CompletedProcess
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg.sql import SQL, Identifier

from tests.helpers.pg_sh import run_pg_sh

pytestmark = pytest.mark.require_pg


@pytest.fixture
def databases(pg_config) -> Iterator[list[str]]:
    """Two databases, the second in LATIN1: Té1 to Té12, each larger than the last,
    in turns in one of them."""
    names = [f"it's pg info {uuid.uuid4().hex[:8]}" for _ in range(2)]
    create = "CREATE DATABASE {} TEMPLATE template0 LOCALE 'C' ENCODING {}"
    with psycopg.connect(pg_config.url, autocommit=True) as server:
        try:
            for name, encoding in zip(names, ("UTF8", "LATIN1"), strict=True):
                server.execute(SQL(create).format(Identifier(name), encoding))
            for i in range(1, 13):
                with psycopg.connect(pg_config.url, dbname=names[i % 2]) as db:
                    # Not CREATE TABLE AS: it grows a table in steps, to equal sizes
                    db.execute(f'CREATE TABLE "Té{i}" (x text)')
                    rows = f"repeat('x', 1000) FROM generate_series(1, {i * 100})"
                    db.execute(f'INSERT INTO "Té{i}" SELECT {rows}')
            yield names
        finally:
            for name in names:
                drop = SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)")
                server.execute(drop.format(Identifier(name)))


def _info(tmp_path: Path, url: str, **stub: str) -> CompletedProcess[str]:
    """`pg.sh info` on the server of *url*, with these settings of the psql stub."""
    psql = shutil.which("psql")
    if psql is None:
        pytest.skip("psql not installed")
    # What the user's own settings print or reformat is not a table
    (tmp_path / ".psqlrc").write_text("\\timing on\n\\pset format wrapped\n")
    server = urlsplit(url)
    env = {
        "PG_STUB_PSQL": psql,
        **stub,
        "_APPINFRA_PG_HOST": server.hostname or "",
        "_APPINFRA_PG_PORT": str(server.port),
        "_APPINFRA_PG_USER": server.username or "",
        "_APPINFRA_PG_PASS": server.password or "",
        "_APPINFRA_PG_REPLICA_ENABLED": "false",
    }
    return run_pg_sh(tmp_path, "info", env=env).result


def _largest_tables(tmp_path: Path, url: str, databases: list[str]) -> str:
    """The section of the report, for a server that has only these databases."""
    output = _info(tmp_path, url, PG_STUB_DATABASES="\n".join(databases)).stdout
    return output.partition("TOP TABLES BY SIZE")[2].partition("ACTIVE CONNECTIONS")[0]


def test_the_ten_largest_of_all_databases(
    tmp_path: Path, pg_config, databases: list[str]
) -> None:
    # A name that starts with a line break is listed as an empty line and its rest
    listed = [databases[0], "", "no such one", databases[1]]
    section = _largest_tables(tmp_path, pg_config.url, listed)
    rows = [[c.strip() for c in x.split("|")] for x in section.splitlines()]
    assert [row[:2] for row in rows if len(row) == 3] == [
        ["database", "table"],
        *([databases[i % 2], f"public.Té{i}"] for i in range(12, 2, -1)),
    ]
    assert "not read: no such one\n" in section


def test_no_tables(tmp_path: Path, pg_config) -> None:
    section = _largest_tables(tmp_path, pg_config.url, [])
    assert "(0 rows)" in section
    assert "not read" not in section


def test_it_says_why_a_database_is_not_read(tmp_path: Path, pg_config) -> None:
    result = _info(tmp_path, pg_config.url, PG_STUB_DATABASES="no such one")
    assert 'database "no such one" does not exist' in result.stderr
    assert "not read: no such one\n" in result.stdout


def test_the_report_goes_on_without_the_tables(tmp_path: Path, pg_config) -> None:
    result = _info(tmp_path, pg_config.url)
    assert "cannot list the databases" in result.stderr
    assert "ACTIVE CONNECTIONS" in result.stdout
    assert result.returncode == 0
