# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The handlers etc/lg.yaml ships, each enabled, built by setup_logging_from_config;
its database handler writes to the database ``db:`` names in ``dbs``."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy

from appinfra.app.core.logging_utils import setup_logging_from_config
from appinfra.config import Config
from appinfra.db.pg.pg import PG
from appinfra.dot_dict import DotDict
from appinfra.log import Logger
from appinfra.log.builder.database.handler import DatabaseHandler

pytestmark = [pytest.mark.require_pg, pytest.mark.usefixtures("clean_env")]

_ETC = Path(__file__).parents[3] / "etc"

# The table the test points the shipped database handler at: its columns are
# the handler's default ones
_DDL = """
CREATE TABLE {table} (
    id SERIAL PRIMARY KEY,
    timestamp TIMESTAMP NOT NULL,
    level VARCHAR(20) NOT NULL,
    logger_name VARCHAR(100) NOT NULL,
    message TEXT NOT NULL,
    module VARCHAR(100),
    function VARCHAR(100),
    line_number INTEGER,
    process_id INTEGER,
    thread_id BIGINT,
    extra_data JSONB,
    exception_info TEXT
)
"""


@pytest.fixture
def table(pg_logger: Logger, pg_config: Any) -> Iterator[str]:
    """A log table of its own in the unittest database, dropped after."""
    name = f"lg_config_{uuid.uuid4().hex[:12]}"
    pg = PG(pg_logger, pg_config)
    try:
        with pg.session() as session:
            session.execute(sqlalchemy.text(_DDL.format(table=name)))
        yield name
        with pg.session() as session:
            session.execute(sqlalchemy.text(f"DROP TABLE IF EXISTS {name}"))
    finally:
        pg.dispose()


def shipped(table: str, tmp_path: Path, pg_config: Any) -> DotDict:
    """etc/infra.yaml's logging, every handler enabled; the file handler
    writes under *tmp_path*, the database one to *table* in the unittest
    database, *pg_config*: loaded before clean_env, it keeps where the
    environment says that database is."""
    infra = Config.from_path(_ETC / "infra.yaml")
    logging_section = infra.logging.dict()
    for section in logging_section["handlers"].values():
        section["enabled"] = True
    handlers = logging_section["handlers"]
    handlers["file"]["file"] = str(tmp_path / "app.log")
    handlers["database"].update(table=table, db="unittest")
    return DotDict(logging=logging_section, dbs={"unittest": pg_config})


def close_all(lg: Logger) -> None:
    """Close *lg*'s handlers, a database one flushing its batch, then close
    the pool of the database it was built with."""
    for handler in lg.handlers:
        handler.close()
        if isinstance(handler, DatabaseHandler):
            handler.handler_config.db_interface.dispose()


def test_every_shipped_handler_builds_once_enabled(
    table: str, tmp_path: Path, pg_config: Any
) -> None:
    config = shipped(table, tmp_path, pg_config)
    lg, _ = setup_logging_from_config(config)
    try:
        assert len(lg.handlers) == len(config.logging.handlers)
        [db] = [h for h in lg.handlers if isinstance(h, DatabaseHandler)]
        built = db.handler_config
        assert (built.table_name, built.batch_size, built.flush_interval) == (
            table,
            10,
            30.0,
        )
        assert isinstance(built.db_interface, PG)
        assert built.critical_flush_enabled is True
        assert built.critical_trigger_fields == ["exception"]
        assert built.critical_flush_timeout == 5.0
        assert built.fallback_to_console is True
    finally:
        close_all(lg)


def test_the_shipped_database_handler_writes_a_record(
    table: str, tmp_path: Path, pg_logger: Logger, pg_config: Any
) -> None:
    lg, _ = setup_logging_from_config(shipped(table, tmp_path, pg_config))
    try:
        lg.warning("written from config", extra={"case": "db"})
    finally:
        close_all(lg)
    pg = PG(pg_logger, pg_config)
    try:
        with pg.session() as session:
            rows = session.execute(
                sqlalchemy.text(f"SELECT level, message FROM {table}")
            ).all()
    finally:
        pg.dispose()
    assert [tuple(r) for r in rows] == [("WARNING", "written from config")]
