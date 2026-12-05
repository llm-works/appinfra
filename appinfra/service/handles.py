# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What the holder of a spawned service asks the manager through."""

from __future__ import annotations

from typing import Any

from ..runtime import Chan, NotRunningError, Task
from .messages import Op, Record, aask, ask
from .state import State


class Handle:
    """A spawned service, as Services.spawn() or Service.spawn() returns it.

    The ``a``-prefixed methods are the same, awaited on an event loop.
    """

    __slots__ = ("_inbox", "_key", "_task", "_record", "name")

    def __init__(
        self,
        inbox: Chan[Any],
        key: int,
        name: str,
        task: Task | None,
        record: Record | None,
    ) -> None:
        self._inbox = inbox
        self._key = key
        self.name = name
        self._task = task  # set by the run that spawned it: stopped from there
        self._record = record  # set in the manager's process: read directly

    @property
    def state(self) -> State:
        """The state the manager last recorded."""
        if self._record is not None:
            return self._record.state
        state: State = ask(self._inbox, Op.LOOK, self._key)
        return state

    def result(self, timeout: float | None = None) -> Any:
        """Wait until the service has left; return what its run returned, or raise
        what it failed with (StoppedError if it was stopped). Read after the
        services have closed too, by a handle of the manager's process."""
        check_timeout(timeout)
        try:
            return ask(self._inbox, Op.RESULT, self._key, timeout)
        except NotRunningError:
            return self._outcome()

    def _outcome(self) -> Any:
        """The outcome of a service that has left, from its record; the
        services having closed, NotRunningError if there is none to read."""
        record = self._record
        if record is None or not record.left:
            raise NotRunningError("services are closed") from None
        error = record.raised_error()
        if error is not None:
            raise error
        return record.result

    def stop(self, timeout: float | None = None) -> None:
        """Stop the service; return once it has left.

        Raises:
            TimeoutError: If it has not left by *timeout*; it is killed then,
                and one on a thread is LOST.
        """
        check_timeout(timeout)
        if self._task is not None:
            self._task.cancel()
        ask(self._inbox, Op.STOP, self._key, timeout)

    def ready(self, timeout: float | None = None) -> State:
        """Wait until the service has come up; return its state.

        Raises:
            DependencyNotRunningError: If it still waits for a dependency at *timeout*.
            HealthTimeoutError: If it is not healthy by *timeout*.
            SetupError: If its setup() failed.
            RunError: If it failed or was stopped while starting.
        """
        check_timeout(timeout)
        state: State = ask(self._inbox, Op.READY, self._key, timeout)
        return state

    async def aresult(self, timeout: float | None = None) -> Any:
        """result(), awaited."""
        check_timeout(timeout)
        try:
            return await aask(self._inbox, Op.RESULT, self._key, timeout)
        except NotRunningError:
            return self._outcome()

    async def astop(self, timeout: float | None = None) -> None:
        """stop(), awaited."""
        check_timeout(timeout)
        if self._task is not None:
            self._task.cancel()
        await aask(self._inbox, Op.STOP, self._key, timeout)

    async def aready(self, timeout: float | None = None) -> State:
        """ready(), awaited."""
        check_timeout(timeout)
        state: State = await aask(self._inbox, Op.READY, self._key, timeout)
        return state


def check_timeout(timeout: float | None) -> None:
    """Refuse a negative *timeout*, before anything is asked."""
    if timeout is not None and timeout < 0:
        raise ValueError(f"timeout must not be negative, got {timeout}")
