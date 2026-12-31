# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""StopSignal: a one-way stop signal, of a task or of whatever is given one."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from . import fork
from .latest import Latest
from .waiter import Unwaited, Waiter

# Taken to make a signal's Latest, by its first wait: one lock for all
# signals, as a lock costs more than a signal and most are never waited on
_making = threading.Lock()


def _is_set(stopped: bool) -> bool:
    """True of a signal's value once it is set."""
    return stopped


class StopSignal:
    """A one-way stop signal: once set, it stays set.

    Checked with ``is_set()``, blocked on with ``wait()``, awaited with
    ``stopped()``, and given to a Chan wait as ``stop=``. A task reads its own
    as ``this_task().stop``. Setting it does nothing but end those waits: a
    task is stopped with ``cancel()``, several together with a Scope.

    A signal is of one process: it does not pickle.
    """

    __slots__ = ("_stopped", "_latest")

    def __init__(self) -> None:
        """A signal not yet set."""
        self._stopped = False
        # Set as the signal is: what the waits wait on. Made by the first
        # wait (_waited()): most signals are only checked
        self._latest: Latest[bool] | None = None

    def __reduce__(self) -> tuple[Any, ...]:
        """TypeError: a copy in another process would never be set."""
        raise TypeError(
            "a StopSignal does not cross to another process: send a Chan, and "
            "set a signal there as a value comes"
        )

    def is_set(self) -> bool:
        """True once the signal is set."""
        return self._stopped

    def set(self) -> None:
        """Set the signal: the waits on it end. Idempotent."""
        self._mark()
        # After the flag: a Latest made meanwhile finds it (_waited())
        latest = self._latest
        if latest is not None:
            latest.set(True)

    def _mark(self) -> None:
        """Half of set(): the signal is set, and the waits on it go on until set()."""
        self._stopped = True

    def wait(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* seconds for the stop; True if the signal is set.

        Raises:
            RuntimeError: If the wait would block an event loop: ``await
                signal.stopped()`` is for there.
        """
        if self._stopped or (timeout is not None and timeout <= 0):
            return self._stopped
        try:
            self._waited().wait(_is_set, timeout)
        except TimeoutError:
            return self._stopped
        return True

    async def stopped(self, timeout: float | None = None) -> bool:
        """wait() for a coroutine, on any event loop: True if the signal is set."""
        if self._stopped or (timeout is not None and timeout <= 0):
            return self._stopped
        try:
            await self._waited().awaited(_is_set, timeout)
        except TimeoutError:
            return self._stopped
        return True

    def on_set(self, wake: Callable[[], None]) -> Callable[[], None]:
        """As appinfra.stop's Stop, for the waits outside the runtime: *wake* is
        called once the signal is set, at once if it is; returns what takes that
        back. It runs under a lock: it wakes a wait, and does nothing else."""
        return self._wakes(Unwaited(wake))

    def _wakes(self, waiter: Waiter) -> Callable[[], None]:
        """Have the stop wake *waiter*, at once if it has come; returns what
        ends that."""
        return self._waited()._wakes(waiter)

    def _waited(self) -> Latest[bool]:
        """The Latest the stop sets, made on the first call."""
        latest = self._latest
        if latest is None:
            fork.check()  # _making may be held there for good
            with _making:
                latest = self._latest
                if latest is None:
                    latest = self._latest = Latest(False)
            # After it is made: a stop that came meanwhile may have missed it
            if self._stopped:
                latest.set(True)
        return latest
