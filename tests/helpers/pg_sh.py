# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Run appinfra/scripts/pg.sh against a stub container runtime and compose command.

The stubs record what pg.sh asks of them instead of starting containers: the
compose command keeps its arguments and the ``_APPINFRA_PG_*`` variables it was
started with, the runtime keeps every ``exec`` with the SQL sent on stdin.
``compose_file`` then reads the compose file pg.sh chose with those variables
substituted, as compose would.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PG_SH = REPO_ROOT / "appinfra" / "scripts" / "pg.sh"

# Stub inputs: no container starts and no image is pulled, so these track no
# pgserver config. They differ from every default (port 5432, role postgres) so
# a value pg.sh hardcodes instead of taking from its input shows up.
CONTAINER = "stub-pg"
IMAGE = "stub/postgres:test"
VERSION = "stub"
PORT = "40101"
PORT_R = "40102"
ROLE = "app_owner"

# Answers `ps` with the containers named in PG_STUB_RUNNING (none by default), with
# `-a` also those in PG_STUB_STOPPED, less what `rm` removed; then PG_STUB_OTHERS more
# names, as on a host running other containers; and every `exec` (the readiness probe
# and the password statement) with success.
# Removes with `rm -f` as podman does: not a primary while its standby is there; and
# nothing with PG_STUB_RM_ERROR, if set.
# Records each exec and its stdin, and warns on stderr, as podman does on some
# hosts; one without stdin fails with PG_STUB_EXEC_ERROR, if set.
# Lists the volumes named in PG_STUB_VOLUMES and records each other volume
# command, which fails with PG_STUB_VOLUME_ERROR, if set.
# Answers `inspect` with the PostgreSQL version PG_STUB_CONTAINER_MAJOR of a container
# or PG_STUB_IMAGE_MAJOR of an image (none if unset), and the user a container was
# created with, PG_STUB_CONTAINER_USER, if set; or with the volumes named in
# PG_STUB_MOUNTS. With PG_STUB_NO_IMAGE the image is there only after a `pull`.
# With PG_STUB_RUNTIME_ERROR every command fails, as without a daemon.
_RUNTIME = """#!/usr/bin/env bash
if [ -n "${PG_STUB_RUNTIME_ERROR:-}" ]; then
  printf '%s\\n' "$PG_STUB_RUNTIME_ERROR" >&2
  exit 1
fi
case "$1" in
  ps)
    names="${PG_STUB_RUNNING:-}"
    case " $* " in *" -a "*) names="$names ${PG_STUB_STOPPED:-}" ;; esac
    for name in $names; do
      grep -qsx -- "$name" "$PG_STUB_DIR/rm.log" || printf '%s\\n' "$name"
    done
    # Not `seq 1 0`: it counts down on macOS
    for ((i = 1; i <= ${PG_STUB_OTHERS:-0}; i++)); do printf 'other-container-%s\\n' "$i"; done
    exit 0 ;;
  inspect)
    case "$*" in
      *.Mounts*) printf '%s\\n' ${PG_STUB_MOUNTS:-} ;;
      *"--type image"*) printf 'A=1\\nPG_MAJOR=%s\\n' "${PG_STUB_IMAGE_MAJOR:-}" ;;
      *) printf 'A=1\\nPG_MAJOR=%s\\n' "${PG_STUB_CONTAINER_MAJOR:-}"
         printf '%s\\n' ${PG_STUB_CONTAINER_USER:+"POSTGRES_USER=$PG_STUB_CONTAINER_USER"} ;;
    esac
    exit 0 ;;
  rm)
    status=0
    for name in "${@:3}"; do
      if [ -n "${PG_STUB_RM_ERROR:-}" ]; then
        printf '%s\\n' "$PG_STUB_RM_ERROR" >&2; status=2
      elif "$0" ps -a | grep -qx -- "${name%-primary}-standby"; then
        echo "Error: $name has dependent containers" >&2; status=2
      else
        printf '%s\\n' "$name" >> "$PG_STUB_DIR/rm.log"
      fi
    done
    exit "$status" ;;
  image)
    [ -z "${PG_STUB_NO_IMAGE:-}" ] || [ -e "$PG_STUB_DIR/pull.log" ]
    exit ;;
  pull)
    printf '%s\\n' "$*" >> "$PG_STUB_DIR/pull.log"
    exit 0 ;;
  volume)
    if [ "$2" = "ls" ]; then
      for name in ${PG_STUB_VOLUMES:-}; do printf '%s\\n' "$name"; done
      exit 0
    fi
    printf '%s\\n' "$*" >> "$PG_STUB_DIR/volume.log"
    if [ -n "${PG_STUB_VOLUME_ERROR:-}" ]; then
      printf '%s\\n' "$PG_STUB_VOLUME_ERROR" >&2
      exit 2
    fi
    exit 0 ;;
  exec)
    shift
    echo 'level=warning msg="stub"' >&2
    if [ "$1" = "-i" ]; then
      printf 'exec %s\\n' "$*" >> "$PG_STUB_DIR/exec.log"
      cat >> "$PG_STUB_DIR/exec.log"
      printf '\\n' >> "$PG_STUB_DIR/exec.log"
    else
      printf 'exec %s\\n' "$*" >> "$PG_STUB_DIR/exec.log"
      if [ -n "${PG_STUB_EXEC_ERROR:-}" ]; then
        printf '%s\\n' "$PG_STUB_EXEC_ERROR" >&2
        exit 2
      fi
    fi
    exit 0 ;;
  *) exit 0 ;;
esac
"""

# Stands in for the host's psql (info, psql): records the password and database
# it was given and reports the server as down, so no test reaches a real server.
# Unless PG_STUB_PSQL names the real psql: it runs that, but answers the query for
# the databases to read with PG_STUB_DATABASES, so a test finds only its own; that
# query fails without it.
_PSQL = """#!/usr/bin/env bash
printf 'PGPASSWORD=%s PGDATABASE=%s\\n' "${PGPASSWORD-<unset>}" "${PGDATABASE-<unset>}" \\
  >> "$PG_STUB_DIR/psql.log"
if [[ "$*" == *"SELECT datname FROM pg_database"* ]]; then
  printf '%s\\n' "${PG_STUB_DATABASES?cannot list the databases}"
elif [ -n "${PG_STUB_PSQL:-}" ]; then
  exec "$PG_STUB_PSQL" "$@"
else
  exit 2
fi
"""

# Waiting costs no time: pg.sh pauses between two readiness probes
_SLEEP = "#!/bin/sh\n"

# Records each call, the containers there at a `down`, and the arguments and wire
# variables of one that starts services.
_COMPOSE = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$PG_STUB_DIR/compose.log"
for arg in "$@"; do
  if [ "$arg" = "down" ]; then
    "$PG_STUB_DIR/runtime" ps -a >> "$PG_STUB_DIR/down.log"
  fi
  if [ "$arg" = "up" ]; then
    printf '%s\\n' "$@" > "$PG_STUB_DIR/compose.args"
    env | grep '^_APPINFRA_PG_' > "$PG_STUB_DIR/compose.env" || true
  fi
done
exit 0
"""

_VAR = re.compile(r"\$\{(\w+)(?::([?-])([^}]*))?\}|\$(\w+)")


@dataclass
class PgShRun:
    """What one pg.sh call did: its output and what the stubs recorded."""

    result: subprocess.CompletedProcess[str]
    stub_dir: Path
    cwd: Path
    compose_args: list[str] = field(default_factory=list)
    compose_env: dict[str, str] = field(default_factory=dict)

    @property
    def exec_log(self) -> str:
        """Every exec into a container, with the SQL sent on stdin."""
        path = self.stub_dir / "exec.log"
        return path.read_text() if path.exists() else ""

    @property
    def psql_log(self) -> str:
        """The password and database each run of the host's psql was given."""
        path = self.stub_dir / "psql.log"
        return path.read_text() if path.exists() else ""

    @property
    def compose_calls(self) -> list[str]:
        """The arguments of every call of the compose command."""
        path = self.stub_dir / "compose.log"
        return path.read_text().splitlines() if path.exists() else []

    def compose_file(self) -> dict[str, Any]:
        """The compose file pg.sh chose, with its variables substituted."""
        path = Path(self.compose_args[self.compose_args.index("-f") + 1])
        env = {**self.compose_env, "PWD": str(self.cwd)}
        return _substitute(yaml.safe_load(path.read_text()), env)


def _substitute(node: Any, env: dict[str, str]) -> Any:
    """Substitute ${VAR}, ${VAR:-default}, ${VAR:?} and $VAR in every string."""
    if isinstance(node, dict):
        return {k: _substitute(v, env) for k, v in node.items()}
    if isinstance(node, list):
        return [_substitute(v, env) for v in node]
    if not isinstance(node, str):
        return node

    def value(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(4)
        if m.group(2) == "-":
            return env.get(name) or m.group(3)
        if m.group(2) == "?" and not env.get(name):
            raise KeyError(f"compose requires {name}")
        return env.get(name, "")

    return _VAR.sub(value, node.replace("$$", "\0")).replace("\0", "$")


def run_pg_sh(
    tmp_path: Path, verb: str, *args: str, env: dict[str, str] | None = None
) -> PgShRun:
    """Run `pg.sh <verb>` from a project directory under tmp_path."""
    stub_dir = tmp_path / "stubs"
    stub_dir.mkdir(exist_ok=True)
    stubs = {"runtime": _RUNTIME, "compose": _COMPOSE, "psql": _PSQL, "sleep": _SLEEP}
    for name, body in stubs.items():
        script = stub_dir / name
        script.write_text(body)
        script.chmod(0o755)
    cwd = tmp_path / "project"
    cwd.mkdir(exist_ok=True)
    full_env = {
        "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "PG_STUB_DIR": str(stub_dir),
        "APPINFRA_CONTAINER_CMD": str(stub_dir / "runtime"),
        "APPINFRA_COMPOSE_CMD": str(stub_dir / "compose"),
        "_APPINFRA_PG_CONTAINER_NAME": CONTAINER,
        "_APPINFRA_PG_IMAGE": IMAGE,
        "_APPINFRA_PG_VERSION": VERSION,
        "_APPINFRA_PG_PORT": PORT,
        "_APPINFRA_PG_PORT_R": PORT_R,
        "_APPINFRA_PG_REPLICA_ENABLED": "true",
        "_APPINFRA_PG_USER": ROLE,
        "_APPINFRA_PG_HOST": "127.0.0.1",
        **(env or {}),
    }
    result = subprocess.run(
        ["bash", str(PG_SH), verb, *args],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    run = PgShRun(result=result, stub_dir=stub_dir, cwd=cwd)
    if (stub_dir / "compose.args").exists():
        run.compose_args = (stub_dir / "compose.args").read_text().splitlines()
        run.compose_env = dict(
            line.split("=", 1)
            for line in (stub_dir / "compose.env").read_text().splitlines()
        )
    return run
