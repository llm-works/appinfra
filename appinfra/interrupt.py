# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""SIGINT and SIGTERM: the handlers appinfra sets for them.

Python runs a signal's handler on the main thread, between any two steps of what
runs there, which may hold a lock or have a change half made. So a handler does
one of two things, and never takes a lock, logs or sets a threading.Event:

- raise KeyboardInterrupt, which unwinds the program: the App's
- note the signal for a loop that looks at it: Noted, a Ticker's

One signal to a program whose main thread waits is supported. Two within
milliseconds, or one while the main thread is inside a lock's ``with``, may skip
a cleanup or hang the program, and nothing here prevents that: see
docs/api/interrupt.md for these cases and how to stay clear of them.
"""

from __future__ import annotations

import signal
import threading
import time
from collections.abc import Callable
from types import FrameType
from typing import Any

# As signal.signal() returns one; None for one not set from Python
Handler = Callable[[int, FrameType | None], Any] | int | None

SIGNALS = (signal.SIGINT, signal.SIGTERM)

# Seconds a noted signal has to end its loop before a further one is passed on
PATIENCE = 1.0
# Seconds Noted.wait() blocks at a time: how late it may see a signal
_POLL = 0.1

_count = 0  # see noted()


def install(handler: Handler) -> dict[signal.Signals, Handler]:
    """Set *handler* for SIGINT and SIGTERM, on the main thread; returns the ones
    before, for restore()."""
    return {signum: signal.signal(signum, handler) for signum in SIGNALS}


def restore(before: dict[signal.Signals, Handler]) -> None:
    """Put back the handlers install() returned; one not set from Python cannot be."""
    for signum, handler in before.items():
        if handler is not None:
            signal.signal(signum, handler)


def noted() -> int:
    """How many signals this process has noted, which so raised nothing."""
    return _count


class Noted:
    """Notes a signal from begin() to end(), instead of raising: the loop that
    runs meanwhile looks at ``came``, or waits with wait(), and ends by itself.

    A further one PATIENCE seconds or more after the first goes to the handler
    from before begin(), as the loop may be stuck: KeyboardInterrupt if that is
    not a Python function. One in between is dropped.
    """

    def __init__(self) -> None:
        self.came: signal.Signals | None = None
        self._since = 0.0
        self._before: dict[signal.Signals, Handler] = {}

    def begin(self) -> None:
        """Start; ValueError off the main thread, as from signal.signal()."""
        self._before = install(self._note)

    def end(self) -> None:
        """Put back the handlers from before begin()."""
        restore(self._before)

    def wait(self, event: threading.Event, secs: float) -> bool:
        """event.wait(secs) that a signal ends too; True if either has come."""
        deadline = time.monotonic() + secs
        while self.came is None:
            left = deadline - time.monotonic()
            if event.wait(max(0.0, min(left, _POLL))):
                return True
            if left <= _POLL:
                return self.came is not None
        return True

    def _note(self, signum: int, frame: FrameType | None) -> None:
        """The handler."""
        global _count
        now = time.monotonic()
        if self.came is None:
            self._since, self.came = now, signal.Signals(signum)
            _count += 1
        elif now - self._since >= PATIENCE:
            before = self._before[signal.Signals(signum)]
            pass_to = before if callable(before) else signal.default_int_handler
            pass_to(signum, frame)
