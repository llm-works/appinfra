# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""`make pg.*` and `appinfra pg` started on the same config file."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MAKE_DIR = REPO / "appinfra" / "scripts" / "make"

CONFIG = """
pgserver:
  name: stub-pg
  version: 18
  host: db.example
  port: 40101
  user: app_owner
"""

# Records what it is asked to connect to, and reports the server as down
PSQL = '#!/bin/sh\necho "$*" >> "$PSQL_LOG"\nexit 2\n'


def _connection(tmp_path: Path, name: str, *command: str, **settings: str) -> str:
    """The arguments the command gives psql, run in the project under tmp_path."""
    log = tmp_path / f"{name}.log"
    inherited = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("INFRA_", "APPINFRA_", "_APPINFRA_"))
        and k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")
    }
    env = {
        **inherited,
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "PYTHON": sys.executable,
        "PYTHONPATH": str(REPO),
        "PSQL_LOG": str(log),
        "APPINFRA_CONTAINER_CMD": "true",
        **settings,
    }
    result = subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    assert log.exists(), result.stdout + result.stderr
    return log.read_text()


@pytest.mark.parametrize(
    ("settings", "server"),
    [
        ({}, "-h db.example -p 40101 -U app_owner "),
        (
            {"INFRA_PGSERVER_HOST": "other.example", "INFRA_PGSERVER_USER": "admin"},
            "-h other.example -p 40101 -U admin ",
        ),
    ],
    ids=["file", "overrides"],
)
def test_both_connect_as_the_config_says(
    tmp_path: Path, settings: dict[str, str], server: str
) -> None:
    """The host and user of pgserver, INFRA_* overrides included, reach both alike."""
    config = tmp_path / "etc" / "infra.yaml"
    config.parent.mkdir()
    config.write_text(CONFIG)
    (tmp_path / "Makefile").write_text(f"include {MAKE_DIR / 'Makefile.pg'}\n")
    psql = tmp_path / "bin" / "psql"
    psql.parent.mkdir()
    psql.write_text(PSQL)
    psql.chmod(0o755)

    cli = (sys.executable, "-m", "appinfra.cli.cli", "--etc-dir", str(config.parent))
    from_make = _connection(tmp_path, "make", "make", "pg.info.short", **settings)
    from_cli = _connection(tmp_path, "cli", *cli, "pg", "info", "--short", **settings)
    assert server in from_make
    assert from_make == from_cli
