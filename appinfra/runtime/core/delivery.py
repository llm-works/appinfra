# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The TaskDones a runtime sends on its tasks' done channels, and which of
them are still under way."""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from typing import Any

from ...log import Logger
from ..chan import Chan, ClosedError
from ..chan.proxy import _ChanProxy
from .ends import _asend, _snapshot
from .loop import LoopHost
from .task import TaskDone, _Task

# Seconds drain() waits at least for the ends still being sent, once its
# deadline has passed: one that crosses to another process arrives well within it
SEND_FLOOR = 0.1


class Delivery:
    """Sends each TaskDone without waiting: at once, or from the loop once a
    full done channel has room. drain() waits for those under way."""

    def __init__(self, lg: Logger, host: LoopHost, lock: threading.Lock) -> None:
        """*lock* is the runtime's: begin() is called with it held."""
        self._lg = lg
        self._host = host
        self._lock = lock
        # The thread of each end report under way that sends a TaskDone, and
        # how many of those the loop has yet to send
        self._reporting: list[int] = []
        self._unsent = 0
        self._reported = threading.Condition(lock)  # one of them is done
        # TaskDones awaiting room on a full done channel; loop thread only.
        # Held here: the loop keeps only a weak reference to a task
        self._sending: set[asyncio.Task[None]] = set()

    def begin(self, t: _Task) -> None:
        """This thread reports an end of *t*, which drain() waits for if it
        sends a TaskDone; under the lock, as *t* leaves the runtime."""
        if t.done_chan is not None:
            self._reporting.append(threading.get_ident())

    def finish(self, t: _Task) -> None:
        """This thread has reported the end of *t*: its TaskDone, if it sends
        one, is sent or left to the loop."""
        if t.done_chan is not None:
            with self._reported:
                self._reporting.remove(threading.get_ident())
                self._reported.notify_all()

    def send(self, t: _Task, end: TaskDone) -> None:
        """Send *end* on *t*'s done channel, if it has one, without waiting: a
        full one gets it from the loop, as it does any end after that one."""
        chan = t.done_chan
        if chan is None:
            return
        if isinstance(chan, _ChanProxy):
            self._on_loop(chan, _snapshot(end))
            return
        if t.done_by == "loop" or not _sent_now(chan, end):
            t.done_by = "loop"
            self._on_loop(chan, end)

    def send_on(self, chan: Chan[TaskDone], end: TaskDone) -> None:
        """Send *end* on *chan* without waiting, as send() does, for an end no
        task of this runtime reports: a spawn a child asked for and was refused."""
        if isinstance(chan, _ChanProxy):
            self._on_loop(chan, _snapshot(end))
            return
        if not _sent_now(chan, end):
            self._on_loop(chan, end)

    def drain(self, deadline: float) -> None:
        """Wait until *deadline*, and SEND_FLOOR seconds at least, until no end
        is being reported or left to the loop, whose stop cancels those left to
        it, logged here."""
        me = threading.get_ident()

        def drained() -> bool:
            # This thread's own report, if an end function called shutdown(),
            # cannot finish meanwhile
            return not self._unsent and all(ident == me for ident in self._reporting)

        with self._reported:
            self._reported.wait_for(
                drained, max(SEND_FLOOR, deadline - time.monotonic())
            )
            left = self._unsent
        if left:
            self._lg.warning("task ends not delivered", extra={"count": left})

    def _on_loop(self, chan: Chan[TaskDone], end: TaskDone) -> None:
        """Send *end* from the loop, once *chan* has room; dropped, and logged,
        if the loop is stopping."""
        # Through the host's gate: once it is stopping, the send would start
        # after the loop took the tasks to cancel, and outlive the loop
        send = functools.partial(self._later, chan, end)
        with self._lock:
            self._unsent += 1
        try:
            self._host._schedule(send)
        except RuntimeError as e:
            self._no_longer_unsent()
            self._lg.warning(
                "task end not delivered",
                extra={"task_id": end.task_id, "task_name": end.name, "exception": e},
            )

    def _later(self, chan: Chan[Any], value: Any) -> None:
        """On the loop: await room for *value* in an asyncio task of its own."""
        sending = asyncio.get_running_loop().create_task(_asend(chan, value))
        self._sending.add(sending)
        sending.add_done_callback(self._sent)

    def _sent(self, sending: asyncio.Task[None]) -> None:
        """On the loop: *sending* has ended."""
        self._sending.discard(sending)
        self._no_longer_unsent()

    def _no_longer_unsent(self) -> None:
        """The loop has sent one of the ends left to it, or will not."""
        with self._reported:
            self._unsent -= 1
            self._reported.notify_all()


def _sent_now(chan: Chan[TaskDone], end: TaskDone) -> bool:
    """Send *end* on *chan* if it has room; dropped if it is closed, as nobody
    receives any more. False only if it is full: the loop is to send it."""
    try:
        chan.send(end, timeout=0)
    except ClosedError:
        return True
    except TimeoutError:
        return False
    return True
