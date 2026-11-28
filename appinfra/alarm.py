# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""SIGALRM-based timeout for a block of code.

A leaf module with no appinfra imports, so the logging package can use it without
an import cycle.
"""

import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any


def _can_arm() -> bool:
    """SIGALRM exists and this is the main thread, the only one that can set a
    signal handler."""
    return (
        hasattr(signal, "SIGALRM")
        and threading.current_thread() is threading.main_thread()
    )


def _disarm(
    previous: Callable[[int, FrameType | None], Any] | int | signal.Handlers | None,
) -> None:
    """Disarm the timer, then restore *previous*, however the disarm ends: an
    expiry landing here raises from it, and the previous handler still goes
    back. Restoring first would let a late expiry reach that handler, by
    default one that terminates the process."""
    try:
        signal.setitimer(signal.ITIMER_REAL, 0)
    finally:
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def alarm_timeout(
    seconds: float, make_exc: Callable[[], BaseException]
) -> Iterator[None]:
    """Raise ``make_exc()`` in the block if it runs longer than ``seconds``.

    The block runs without a timeout when ``seconds`` is not positive, off the main
    thread, where Python cannot set a signal handler, on platforms without SIGALRM,
    when a timer is already armed (the outer deadline then applies, and its timer
    and handler are left untouched), and when the current SIGALRM handler was not
    installed from Python (``getsignal`` returns None): it could not be put back.

    The previous SIGALRM handler is restored on exit.

    An expiry is never lost: one whose exception never left the block (it
    landed in a finalizer, a gc callback or ``__del__``, where Python reports
    it as unraisable and goes on, or the block caught it) is raised again as
    the block ends.
    """
    if (
        seconds <= 0
        or not _can_arm()
        or signal.getitimer(signal.ITIMER_REAL)[0] > 0
        or signal.getsignal(signal.SIGALRM) is None
    ):
        yield
        return

    fired = False

    def expired(signum: int, frame: FrameType | None) -> None:
        nonlocal fired
        fired = True
        raise make_exc()

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        _disarm(previous)
    if fired:  # the block ended normally: its expiry was swallowed
        raise make_exc()
