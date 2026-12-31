# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Entry of the ``make pg.*`` targets: run a pg.sh verb from a config file.

    python -m appinfra.cli.tools.pg_make <config-file> <key> <verb> [args...]

The file loads through ``Config``, so ``!include`` and ``INFRA_*`` overrides
apply as they do for the application, and ``<key>`` (``APPINFRA_PG_CONFIG_KEY``)
goes through the projection of the ``appinfra pg`` tools. ``clean`` drops every
database the project creates on the server; ``erase --list`` only shows what an
erase removes, and exits 3 when that is nothing.

It runs when a pg target runs, not while make parses: loading ``Config``
costs about 0.1s, which every make invocation would otherwise pay.
"""

import sys
from pathlib import Path

import yaml

from ...config import Config
from ...errors import ConfigError, DependencyError
from .pg_tool import (
    _created_databases,
    _databases_env,
    _exec_pg,
    _show_erase_preview,
)

_USAGE = (
    "usage: python -m appinfra.cli.tools.pg_make <config-file> <key> <verb> [args...]"
)

# Exit code of `erase --list` that ends pg.server.clean before it asks
_NOTHING_TO_ERASE = 3


def main(argv: list[str]) -> int:
    """Load the config file and run the pg.sh verb; returns its exit code."""
    if len(argv) < 3:
        print(_USAGE, file=sys.stderr)
        return 2
    path, key, verb, *args = argv
    if not Path(path).is_file():
        print(f"pg: config file not found: {path}", file=sys.stderr)
        return 2
    try:
        cfg = Config.from_path(path)
        if [verb, *args] == ["erase", "--list"]:
            code = _show_erase_preview(cfg, path, key)
            return 0 if code is None else code or _NOTHING_TO_ERASE
        env = {}
        if verb == "clean":
            env = _databases_env(_created_databases(cfg, key).values())
        return _exec_pg(cfg, verb, extra_args=args, extra_env=env, key=key)
    except (ConfigError, DependencyError, ValueError, yaml.YAMLError) as e:
        print(f"pg: {path}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
