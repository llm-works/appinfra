# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Group: tasks spawned together and waited for together, at most so many at
once, the first failure stopping the rest. Built on spawn() and Chan alone:
one task of the group's own holds its state and starts every task; spawn()
and wait() only send to that task or wait on what it closes, so no state is
shared under a lock."""

from __future__ import annotations

import contextlib
import dataclasses
import time
from collections.abc import Callable
from typing import Any

from .chan import Chan, aselect, select
from .chan import ClosedError as ChanClosedError
from .chan import Recv as ChanRecv
from .chan import Send as ChanSend
from .core.task import Spawner, Task, TaskDone
from .errors import StoppedError

_WAITED = "the group was waited for: it takes no more tasks"


class Group:
    """Tasks spawned together: spawn() starts each, wait() waits for all and
    gives their results in spawn order. At most *limit* run at once: spawn()
    waits for a slot, try_spawn() refuses. The first task to fail stops the
    others, as soon as its end is seen, and wait() raises its error.

    The tasks derive their tokens as the *spawner*'s spawn() does: from the
    calling task's, so a stop of the caller stops them, and its wait() ends
    with StoppedError. A group is waited for once: spawn() refuses after
    wait(). spawn() and wait() block: from a coroutine, run them off the loop.

    Example:
        g = Group(this_task(), limit=8)
        for name in names:
            g.spawn(lookup, name)
        versions = g.wait()
    """

    def __init__(
        self, spawner: Spawner, limit: int | None = None, *, name: str | None = None
    ) -> None:
        """A group spawning on *spawner* (a Runtime, or this_task()), at most
        *limit* tasks at once (None: no limit), each named *name* unless
        spawn() names it.

        Raises:
            ValueError: If *limit* is below 1.
        """
        if limit is not None and limit < 1:
            raise ValueError(f"limit must be 1 or more, or None, not {limit}")
        self._name = name
        # A slot taken per task asked for, given back as it ends: a send waits
        # while limit are taken
        self._slots: Chan[None] | None = None if limit is None else Chan(limit)
        # Closed by wait(), never sent on: a spawn() waiting for a slot ends
        self._closed: Chan[None] = Chan(0)
        # Unbounded: asking never waits on the group's own task
        self._requests: Chan[_Request] = Chan(None)
        self._finished: Chan[None] = Chan(0)
        # Closed by the group's own task at its first error, never sent on
        self._failed: Chan[None] = Chan(0)
        self._owner = _Owner(
            spawner, self._requests, self._slots, self._finished, self._failed
        )
        # The group's own task's end, sent even when the runtime skips its
        # call, its token stopped before it ran
        self._owner_end: Chan[TaskDone] = Chan(1)
        spawner.spawn(self._owner.run, name="group", done=self._owner_end)

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        process: bool = False,
    ) -> None:
        """Spawn *fn*(*args*) in the group, as the spawner's spawn() does;
        while *limit* tasks run, wait for one to end first. Its result comes
        from wait(), and so does a failure to start it.

        Raises:
            RuntimeError: Once the group was waited for.
            StoppedError: If the group was stopped while this call waited for
                a slot, or the calling task is told to stop while waiting.
        """
        self._take_slot(None)
        self._ask(_Request(fn, args, name or self._name, process))

    def try_spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        process: bool = False,
    ) -> bool:
        """spawn(), unless *limit* tasks run.

        Returns:
            False, at once, if *limit* tasks run.

        Raises:
            As spawn().
        """
        try:
            self._take_slot(0)
        except TimeoutError:
            return False
        self._ask(_Request(fn, args, name or self._name, process))
        return True

    def wait(self, timeout: float | None = None) -> list[Any]:
        """Take no more tasks, and wait up to *timeout* seconds for every
        task to end.

        Returns:
            Each task's result, in spawn order.

        Raises:
            TimeoutError: If a task is still running after *timeout*.
            StoppedError: If the calling task is told to stop meanwhile.
            BaseException: The first task's error, once all have ended.
        """
        self._close()
        deadline = _deadline(timeout)
        try:
            # Nothing is sent on _finished: it ends the wait as it closes
            _, end = select(
                ChanRecv(self._finished), ChanRecv(self._owner_end), timeout=timeout
            )
        except ChanClosedError:
            pass
        else:
            self._take_over(end, _rest(deadline))
        # Written before the close the wait ended on
        outcome = self._owner.outcome
        if isinstance(outcome, BaseException):
            raise outcome
        assert outcome is not None, "set before _finished is closed"
        return list(outcome)

    def _close(self) -> None:
        """Take no more tasks: a spawn() asked before this is started, one
        after it refused; the group's own task ends once all have ended."""
        self._requests.close()
        self._closed.close()

    def _take_over(self, end: TaskDone, timeout: float | None) -> None:
        """Finish the group for its own task, whose *end* the caller has just
        received: the task is gone, and its state is the caller's alone. One
        that cannot finish within *timeout* hands *end* on to the next.

        Raises:
            TimeoutError: If a task is still running after *timeout*.
            StoppedError: If the calling task is told to stop meanwhile.
        """
        try:
            self._owner.drain(timeout)
        except BaseException:
            self._hand_back(end)
            raise

    def _hand_back(self, end: TaskDone) -> None:
        """Put back the end of the group's own task, for the next caller:
        its channel holds one, and the caller took it."""
        self._owner_end.send(end, timeout=0)

    def _take_slot(self, timeout: float | None) -> None:
        """Take a slot, waiting up to *timeout* seconds while *limit* tasks
        run; a wait(), or the end of the group's own task, ends the wait.

        Raises:
            RuntimeError: Once the group was waited for.
            StoppedError: If the group was stopped, its own task ended, or
                the calling task is told to stop while waiting.
            TimeoutError: If no slot freed in time.
        """
        if self._slots is None:
            return
        try:
            index, end = select(
                ChanSend(self._slots, None),
                ChanRecv(self._closed),
                ChanRecv(self._finished),
                ChanRecv(self._owner_end),
                timeout=timeout,
            )
        except ChanClosedError:
            index = -1
        if index == 0:
            return
        if index == 3:
            # Its own task ended: wait() takes over from it, not spawn()
            self._hand_back(end)
        if self._was_waited():
            raise RuntimeError(_WAITED)
        raise StoppedError("the group was stopped")

    def _was_waited(self) -> bool:
        """True once wait() has closed the group to new tasks."""
        try:
            self._closed.recv(timeout=0)
        except ChanClosedError:
            return True
        except TimeoutError:
            pass
        return False

    def _ask(self, request: _Request) -> None:
        """Ask the group's own task to start *request*.

        Raises:
            RuntimeError: Once the group was waited for.
        """
        try:
            self._requests.send(request)
        except ChanClosedError:
            # Refused: give back the slot taken for it
            if self._slots is not None:
                with contextlib.suppress(TimeoutError):
                    self._slots.recv(timeout=0)
            raise RuntimeError(_WAITED) from None


@dataclasses.dataclass(frozen=True, slots=True)
class _Request:
    """A task spawn() asks the group's own task to start."""

    fn: Callable[..., Any]
    args: tuple[Any, ...]
    name: str | None
    process: bool


class _Owner:
    """The group's own task and its state, which that task alone touches:
    the tasks it started, their order, results, the first error. The one
    field read elsewhere is *outcome*: written before *finished* is closed,
    and read by wait() only once it is.

    A task stopped before it finished (with its caller, or before it ever
    ran) leaves the rest to whoever receives its end: that caller then owns
    the state, takes the ends of the tasks still running, and finishes. One
    that cannot finish in time hands the end on, for the next caller."""

    def __init__(
        self,
        spawner: Spawner,
        requests: Chan[_Request],
        slots: Chan[None] | None,
        finished: Chan[None],
        failed: Chan[None],
    ) -> None:
        self._spawner = spawner
        self._requests = requests
        self._slots = slots
        self._finished = finished
        self._failed = failed
        self._ends: Chan[TaskDone] = Chan(None)  # each task's end
        self._running: dict[int, Task] = {}
        self._order: list[int] = []  # task ids in spawn order
        self._results: dict[int, Any] = {}
        self._error: BaseException | None = None
        self.outcome: list[Any] | BaseException | None = None

    async def run(self) -> None:
        """Start each task asked for and take each end, until wait() closed
        the requests and every task has ended; then end wait()."""
        try:
            await self._serve()
            while self._running:
                await self._ended(await self._ends.arecv())
            if self._error is not None:
                self.outcome = self._error
            else:
                self.outcome = [self._results[task_id] for task_id in self._order]
        finally:
            if self.outcome is not None or not self._running:
                self.finish()
            else:
                # Stopped with tasks running: tell them to stop; whoever
                # receives this task's end waits for them (drain())
                for task in self._running.values():
                    task.cancel()

    def drain(self, timeout: float | None) -> None:
        """Take the ends of the tasks still running, up to *timeout* seconds,
        then finish: by whoever received the end of this task, stopped
        before it finished.

        Raises:
            TimeoutError: If a task is still running after *timeout*.
            StoppedError: If the calling task is told to stop meanwhile.
        """
        deadline = _deadline(timeout)
        while self._running:
            self._record(self._ends.recv(timeout=_rest(deadline)))
            if self._slots is not None:
                with contextlib.suppress(TimeoutError):
                    self._slots.recv(timeout=0)
        self.finish()

    def finish(self) -> None:
        """Publish the outcome and end every wait on the group. With no
        outcome yet, the group's task was stopped, with its caller: the
        outcome is the first task's error, or the stop if none failed."""
        if self.outcome is None:
            if self._error is None:
                self._fail(StoppedError("the group was stopped"))
            self.outcome = self._error
        self._finished.close()

    async def _serve(self) -> None:
        """Take requests and ends as they come, until the requests are
        closed and drained."""
        while True:
            try:
                index, value = await aselect(
                    ChanRecv(self._requests), ChanRecv(self._ends)
                )
            except ChanClosedError:
                return  # _ends is never closed: the requests are done
            if index == 0:
                await self._start(value)
            else:
                await self._ended(value)

    async def _start(self, request: _Request) -> None:
        """Start the task *request* asks for, its end on this task's channel;
        none once a task has failed. A start that fails is the group's
        error, as a task's would be."""
        if self._error is not None:
            await self._free_slot()
            return
        try:
            task = self._spawner.spawn(
                request.fn,
                *request.args,
                name=request.name,
                done=self._ends,
                process=request.process,
            )
        except BaseException as e:
            # A sync call: no cancellation of this task can arrive inside it
            self._fail(e)
            await self._free_slot()
            return
        self._running[task.id] = task
        self._order.append(task.id)

    async def _ended(self, end: TaskDone) -> None:
        """Take *end*, and give back its slot."""
        self._record(end)
        await self._free_slot()

    def _record(self, end: TaskDone) -> None:
        """Take *end*: its result, or its error as the group's if first."""
        del self._running[end.task_id]
        if end.error is None:
            self._results[end.task_id] = end.result
        else:
            self._fail(end.error)

    def _fail(self, error: BaseException) -> None:
        """Make *error* the group's, if it is the first, stop the tasks still
        running, and say so on *failed*."""
        if self._error is None:
            self._error = error
            for task in self._running.values():
                task.cancel()
            self._failed.close()

    async def _free_slot(self) -> None:
        """Give back the slot spawn() took for a task that has ended or
        was not started."""
        if self._slots is not None:
            await self._slots.arecv()


def _deadline(timeout: float | None) -> float | None:
    """The monotonic time *timeout* seconds from now; None for no limit."""
    return None if timeout is None else time.monotonic() + timeout


def _rest(deadline: float | None) -> float | None:
    """Seconds left until *deadline*, never negative; None for no limit."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
