# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services left open when the interpreter exits are stopped, in order, before
their runtime: each is torn down."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

# Seconds the script may take to start its services and exit; reached only if
# the exit hangs
DUE = 60

# Starts two services, the second depending on the first, then exits without
# close() or shutdown(); teardown() prints what only a graceful stop reaches
SCRIPT = """
from appinfra.runtime import Runtime
from appinfra.service import Service, Services
from tests.helpers.lg import quiet_lg


class Marks(Service):
    def __init__(self, lg, name, deps=()):
        self._lg, self._name, self._deps = lg, name, deps

    @property
    def name(self):
        return self._name

    @property
    def depends_on(self):
        return list(self._deps)

    def run(self):
        self.stopping.wait()

    def teardown(self):
        print(f"{self._name} torn", flush=True)


lg = quiet_lg()
rt = Runtime(lg)
rt.start()
services = Services(lg, rt, on=rt, stop_timeout=5.0)
api = services.spawn(Marks(lg, "api", deps=("db",)))
services.spawn(Marks(lg, "db"))
api.healthy(timeout=30.0)
print("running", flush=True)
"""


def test_services_left_open_stop_at_exit_dependents_first() -> None:
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=DUE,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["running", "api torn", "db torn"], (
        result.stdout
    )
