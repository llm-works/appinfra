# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The wait of a coroutine for something that happens once, on any thread:
a task's end."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

from .chan.waits import waiting


async def _until(
    register: Callable[[Callable[[], None]], Callable[[], None]],
    happened: Callable[[], bool],
    timeout: float | None,
) -> bool:
    """Await until *happened*() or *timeout* seconds pass, woken by the function
    given to *register*; returns whether it happened."""
    if happened():
        return True
    if timeout is not None and timeout <= 0:
        return False
    loop = asyncio.get_running_loop()
    future: asyncio.Future[bool] = loop.create_future()

    def wake() -> None:
        # On the thread it happens on, which may not be the loop's
        with contextlib.suppress(RuntimeError):  # the loop has closed
            loop.call_soon_threadsafe(_settle, future, True)

    forget = register(wake)
    timer = None
    if timeout is not None:
        timer = loop.call_later(timeout, _settle, future, False)
    try:
        # As things stand: what happens as the time runs out has its wake
        # still queued behind the timer
        with waiting():
            return await future or happened()
    finally:
        forget()
        if timer is not None:
            timer.cancel()


def _settle(future: asyncio.Future[bool], happened: bool) -> None:
    """On its loop: end the wait *future* is of, unless it has ended already."""
    if not future.done():
        future.set_result(happened)
