# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Ending a wait early: what a stop is, a plain one, and the waits that take it.

A class of appinfra that waits takes a ``stop``, None by default: nothing ends
its wait early then. A task of ``appinfra.runtime`` has a stop of its own,
``this_task().stop``; a program without a runtime makes a StopEvent.
"""

import contextlib
import functools
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, Protocol

__all__ = ["StopEvent", "StopLike", "StoppedError", "sleep"]


class StoppedError(Exception):
    """A wait ended because the stop it was given was set."""


class StopLike(Protocol):
    """What a wait takes as ``stop=``: once set, it stays set."""

    def is_set(self) -> bool:
        """True once set."""
        ...

    def on_set(self, wake: Callable[[], None]) -> Callable[[], None]:
        """Have *wake* called once the stop is set, at once if it is; returns
        what takes that back.

        *wake* runs on the thread that sets the stop, maybe under a lock of the
        stop: it only wakes a wait. It neither blocks nor raises, nor calls the
        stop or what on_set() returned.
        """
        ...


class StopEvent(threading.Event):
    """A threading.Event that is a StopLike.

    Never clear() it: a stop stays set. Nor set() it in a signal handler, as any
    threading.Event: it takes a lock.
    """

    def __init__(self) -> None:
        """An event not yet set."""
        super().__init__()
        self._wakes_lock = threading.Lock()
        self._wakes: dict[object, Callable[[], None]] = {}

    def __reduce__(self) -> tuple[Any, ...]:
        """TypeError: a copy in another process would never be set."""
        raise TypeError(
            "a StopEvent does not cross to another process, where a copy would "
            "never be set: make one there"
        )

    def set(self) -> None:
        """Set the event and end the waits given it."""
        with self._wakes_lock:
            super().set()
            wakes, self._wakes = self._wakes, {}
        for wake in wakes.values():
            wake()

    def on_set(self, wake: Callable[[], None]) -> Callable[[], None]:
        """As StopLike.on_set()."""
        key = object()
        with self._wakes_lock:
            waits = not self.is_set()
            if waits:
                self._wakes[key] = wake
        if not waits:
            wake()
        return functools.partial(self._forget, key)

    def _forget(self, key: object) -> None:
        """Take back the on_set() of *key*."""
        with self._wakes_lock:
            self._wakes.pop(key, None)


@contextlib.contextmanager
def waking(stop: StopLike | None, wake: Callable[[], None]) -> Iterator[None]:
    """Have *stop*, if there is one, call *wake* if it is set by the block's end."""
    if stop is None:
        yield
        return
    undo = stop.on_set(wake)
    try:
        yield
    finally:
        undo()


def check_stop(stop: StopLike | None, message: str) -> None:
    """Raise StoppedError with *message* if there is a *stop* and it is set."""
    if stop is not None and stop.is_set():
        raise StoppedError(message)


def wait(event: threading.Event, secs: float, stop: StopLike | None = None) -> bool:
    """Wait up to *secs* seconds for *event*; False if it was not set in time.

    The event is of this wait alone: *stop* sets it to end the wait.

    Raises:
        StoppedError: Once *stop* is set.
    """
    with waking(stop, event.set):
        came = event.wait(secs)
    check_stop(stop, "stopped while waiting")
    return came


def sleep(secs: float, stop: StopLike | None = None) -> None:
    """time.sleep(), which *stop* ends.

    Raises:
        StoppedError: Once *stop* is set.
    """
    if stop is None:
        time.sleep(secs)
    else:
        wait(threading.Event(), secs, stop)
