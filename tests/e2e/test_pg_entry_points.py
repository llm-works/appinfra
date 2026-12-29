# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""`make pg.*` and `appinfra pg` started in a project with a config file."""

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
dbs:
  main: {url: "postgresql://127.0.0.1:40101/app", create_db: true}
  test: {url: "postgresql://127.0.0.1:40101/app_test", create_db: true}
"""

# Records its arguments and fails: to pg.sh, psql finds the server down and the
# container runtime no container
RECORDER = '#!/bin/sh\necho "$*" >> "$CALL_LOG"\nexit 2\n'


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project with a config file, a Makefile and recorders in bin/."""
    for name in ("etc", "bin"):
        (tmp_path / name).mkdir()
    (tmp_path / "etc" / "infra.yaml").write_text(CONFIG)
    (tmp_path / "Makefile").write_text(
        f"include {MAKE_DIR / 'Makefile.utils'}\ninclude {MAKE_DIR / 'Makefile.pg'}\n"
    )
    for name in ("psql", "stub-runtime"):
        stub = tmp_path / "bin" / name
        stub.write_text(RECORDER)
        stub.chmod(0o755)
    return tmp_path


def _run(
    project: Path, log: Path, *command: str, answer: str = "", **settings: str
) -> str:
    """The output of the command, whose recorders write to *log*."""
    inherited = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("INFRA_", "APPINFRA_", "_APPINFRA_"))
        and k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")
    }
    env = {
        **inherited,
        "PATH": f"{project / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "PYTHON": sys.executable,
        "PYTHONPATH": str(REPO),
        "CALL_LOG": str(log),
        "APPINFRA_CONTAINER_CMD": "true",
        **settings,
    }
    result = subprocess.run(
        command,
        cwd=project,
        env=env,
        input=answer,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.stdout + result.stderr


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
    project: Path, settings: dict[str, str], server: str
) -> None:
    """The host and user of pgserver, INFRA_* overrides included, reach both alike."""
    cli = (sys.executable, "-m", "appinfra.cli.cli", "--etc-dir", str(project / "etc"))
    connections = []
    for command in (("make", "pg.info.short"), (*cli, "pg", "info", "--short")):
        log = project / f"{len(connections)}.log"
        output = _run(project, log, *command, **settings)
        assert log.exists(), output
        connections.append(log.read_text())
    assert server in connections[0]
    assert connections[0] == connections[1]


@pytest.mark.parametrize(("answer", "goes_on"), [("n\n", False), ("y\n", True)])
def test_make_clean_names_the_databases_before_asking(
    project: Path, answer: str, goes_on: bool
) -> None:
    log = project / "runtime.log"
    runtime = {"APPINFRA_CONTAINER_CMD": "stub-runtime"}
    output = _run(project, log, "make", "pg.clean", answer=answer, **runtime)
    shown, asked, _ = output.partition("Are you sure?")
    assert asked, output
    assert "'stub-pg'" in shown and "app app_test" in shown
    assert log.exists() is goes_on  # the container runtime, asked for the server
