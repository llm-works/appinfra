# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Jobs the e2e scripts spawn: importable, as a child process loads them by name."""

from __future__ import annotations

import asyncio
import os

from appinfra.log import Logger
from appinfra.runtime import Chan, sync_lane, this_task
from appinfra.service import AsyncService, Service


def parked(started: Chan[bool]) -> None:
    """Say it has started, wait for its stop, then print that it was stopped."""
    started.send(True)
    this_task().stop.wait()
    print("stopped", flush=True)


# The census's units: each logs a record, as any task does, posts its process
# id, then parks


def _running(up: Chan[int]) -> None:
    """Log that this unit runs, and tell the census where."""
    this_task().lg.warning("census unit running")
    up.post(os.getpid())


async def parked_async(up: Chan[int]) -> None:
    """Park on the event loop."""
    _running(up)
    await asyncio.Event().wait()


def parked_sync(up: Chan[int]) -> None:
    """Park a thread on its stop."""
    _running(up)
    this_task().stop.wait()


class Logging(AsyncService):
    """An async service that logs a record, then parks."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    async def run(self) -> None:
        self.lg.warning("census unit running")
        await asyncio.Event().wait()


class LoggingSync(Service):
    """A sync service that logs a record, then parks on its stop."""

    def __init__(self, lg: Logger, name: str) -> None:
        self._lg, self._name = lg, name

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self.lg.warning("census unit running")
        self.stopping.wait()


async def in_async_call(up: Chan[int]) -> None:
    """Park in a call of an async function."""
    await this_task().call(parked_async, up)


async def in_plain_call(up: Chan[int]) -> None:
    """Park in a call of a plain function."""
    await this_task().call(parked_sync, up)


@sync_lane
async def in_held_call(up: Chan[int]) -> None:
    """Park in a call of a plain function, on the thread its task holds."""
    await this_task().call(parked_sync, up)


@sync_lane
async def held_parked(up: Chan[int]) -> None:
    """Park on the event loop, in no call, holding a thread for its calls."""
    await parked_async(up)


async def until_stopped(up: Chan[int]) -> None:
    """Park on the event loop until its task's stop: a cancel does not end it."""
    _running(up)
    await this_task().stop.stopped()


async def in_uninterrupted_call(up: Chan[int]) -> None:
    """Park in a call of an async function run to its end through a cancel."""
    await this_task().call(until_stopped, up, uninterrupted=True)
