# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The wait of a coroutine for something that happens once, on any thread:
a token's stop, a task's end."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable


async def _until(
    register: Callable[[Callable[[], None]], Callable[[], None]],
    happened: Callable[[], bool],
    timeout: float | None,
) -> bool:
    """Await on the caller's loop until it has *happened* or *timeout* seconds
    have passed. With a *timeout* of 0 it answers at once and registers
    nothing. Cancelled, it leaves nothing behind.

    *register* takes the function to call as it happens, on whichever thread
    that is (at once, if it has happened already), and returns what
    unregisters it. *happened* is read without waiting, and stays true once
    it is. The timeout is a timer on the loop, not wait_for(): nothing is
    cancelled to end the wait.

    Returns:
        Whether it has happened, as things stand when the wait ends.
    """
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
        return await future or happened()
    finally:
        forget()
        if timer is not None:
            timer.cancel()


def _settle(future: asyncio.Future[bool], happened: bool) -> None:
    """On its loop: end the wait *future* is of, with whether it has
    *happened* or the time is up; unless the wait has ended already, or a
    cancel ended it."""
    if not future.done():
        future.set_result(happened)
