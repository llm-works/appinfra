# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An event loop's clock, held by a test: its timers come due when the test
says, not as real time passes."""

import asyncio
from collections.abc import Callable
from typing import TypeVar

import pytest

from appinfra.runtime import until

T = TypeVar("T")


def hold_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Hold the clock of the running loop where it stands, until the test
    ends.

    Returns:
        A function that moves the clock forward by so many seconds. The
        timers due by then run in the loop's next pass, the earlier
        deadline first; a loop promises no order for equal deadlines.
    """
    loop = asyncio.get_running_loop()
    now = loop.time()

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(loop, "time", lambda: now)
    return advance


def record_settles(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Record what settles the runtime's awaited waits (a token's stopped(),
    a task's ajoin()), until the test ends. Private: until._settle().

    Returns:
        A list that gains one value for each call, in order: False from a
        wait's timer, True from the wake of what it waits for.
    """
    calls: list[bool] = []
    settle = until._settle

    def record(future: asyncio.Future[bool], happened: bool) -> None:
        calls.append(happened)
        settle(future, happened)

    monkeypatch.setattr(until, "_settle", record)
    return calls


async def settled(future: asyncio.Future[T], turns: int = 5) -> T:
    """The result of *future*, which the timers now due are to settle within
    *turns* passes of the loop. Bounded by passes, not by time: awaited
    alone, a future nothing settles would wait for ever, and a timeout on a
    held clock never comes due.

    Raises:
        AssertionError: If *future* is not done after *turns* passes.
    """
    for _ in range(turns):
        if future.done():
            break
        await asyncio.sleep(0)
    assert future.done(), f"not settled within {turns} passes of the loop"
    return future.result()
