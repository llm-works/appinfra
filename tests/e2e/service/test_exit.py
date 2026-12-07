# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services left open when the interpreter exits are stopped, in order, before
their runtime: each is torn down. One that does not stop does not hold the exit."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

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

# As SCRIPT, with one service whose run() is a coroutine
ASYNC_SCRIPT = """
import asyncio

from appinfra.runtime import Runtime
from appinfra.service import AsyncService, Services
from tests.helpers.lg import quiet_lg


class Marks(AsyncService):
    def __init__(self, lg):
        self._lg = lg

    @property
    def name(self):
        return "a"

    async def run(self):
        await asyncio.Event().wait()

    async def teardown(self):
        print("a torn", flush=True)


lg = quiet_lg()
rt = Runtime(lg)
rt.start()
services = Services(lg, rt, on=rt, stop_timeout=5.0)
services.spawn(Marks(lg)).healthy(timeout=30.0)
print("running", flush=True)
"""

# Exits with an async service stuck for good in the step argv names, and given
# no time to stop
STUCK_SCRIPT = """
import asyncio
import contextlib
import sys
import threading

from appinfra.runtime import Config, Runtime
from appinfra.service import AsyncService, Services
from tests.helpers.lg import quiet_lg

step = sys.argv[1]
stuck = threading.Event()


class Stuck(AsyncService):
    def __init__(self, lg):
        self._lg = lg

    @property
    def name(self):
        return "a"

    async def setup(self):
        await self._stick("setup")

    async def run(self):
        await asyncio.Event().wait()

    async def teardown(self):
        await self._stick("teardown")

    async def _stick(self, where):
        if where != step:
            return
        stuck.set()
        while True:  # whatever cancels it
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.Event().wait()


lg = quiet_lg()
rt = Runtime(lg, Config(stop_timeout=0.1))
rt.start()
services = Services(lg, rt, on=rt, stop_timeout=0)
handle = services.spawn(Stuck(lg))
if step == "teardown":
    handle.healthy(timeout=30.0)
    threading.Thread(target=handle.stop, args=(60.0,), daemon=True).start()
stuck.wait()
print("stuck", flush=True)
"""


def run_to_exit(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    """*script*'s outcome, run as a process of its own."""
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=DUE,
    )


def test_services_left_open_stop_at_exit_dependents_first() -> None:
    result = run_to_exit(SCRIPT)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["running", "api torn", "db torn"], (
        result.stdout
    )


def test_an_async_service_left_open_is_torn_down_at_exit() -> None:
    result = run_to_exit(ASYNC_SCRIPT)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["running", "a torn"], (
        result.stdout + result.stderr
    )


@pytest.mark.parametrize("step", ["setup", "teardown"])
def test_an_async_service_that_does_not_stop_does_not_hold_the_exit(step: str) -> None:
    """Given up on while it ignores every cancel, the kill's too."""
    result = run_to_exit(STUCK_SCRIPT, step)

    assert result.returncode == 0, result.stderr
    assert "stuck" in result.stdout.splitlines(), result.stdout + result.stderr
