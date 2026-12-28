# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A lost task: still running after its hard stop, it has ended for the
runtime, as every wait for it and every end report says."""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import pickle
import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, call

import pytest

from appinfra.runtime import (
    Chan,
    FlatTimeout,
    Group,
    Pool,
    ReducedTimeout,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    TaskLostError,
)
from appinfra.runtime.core.process import _ProcessTask
from appinfra.runtime.core.thread import _ThreadTask
from appinfra.testing import FakeClock
from tests.helpers.lg import quiet_lg
from tests.helpers.reach import seconds
from tests.helpers.runtime import Finalized, local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 5.0

# What reads the time as a task is lost, and as its call ends after all
END_CLOCKS = [
    "appinfra.runtime.core.base",
    "appinfra.runtime.core.cancel.tree",
    "appinfra.runtime.core.ending",
    "appinfra.runtime.core.ends",
]


class Deaf:
    """Runs until *release* is set, whatever its stop says, and returns
    "late"; *entered* is set once it runs."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.returned = threading.Event()

    def __call__(self) -> str:
        self.entered.set()
        try:
            self.release.wait(DUE * 2)
            return "late"
        finally:
            self.returned.set()


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(MagicMock(), local_config())
    runtime.start()
    yield runtime
    runtime.cancel().join()


@pytest.fixture
def deaf() -> Iterator[Deaf]:
    """A function deaf to its stop, released as the test ends."""
    fn = Deaf()
    yield fn
    fn.release.set()


class TestAThreadTaskLost:
    def test_it_has_ended_with_a_lost_error(self, rt: Runtime, deaf: Deaf) -> None:
        task = rt.spawn(deaf, name="deaf")
        assert deaf.entered.wait(DUE)
        task.kill()
        assert task.lost and not task.alive()
        assert task.join(0) is True
        with pytest.raises(TaskLostError, match=f"task {task.id} "):
            task.wait(0)

    def test_a_wait_under_way_ends_as_it_is_lost(self, rt: Runtime, deaf: Deaf) -> None:
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        waiting, joined = threading.Event(), []

        def join() -> None:
            waiting.set()
            joined.append(task.join(DUE * 2))

        joiner = threading.Thread(target=join, daemon=True)
        joiner.start()
        assert waiting.wait(DUE)
        task.kill()
        joiner.join(DUE)
        assert joined == [True]

    def test_an_await_under_way_ends_as_it_is_lost(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        awaiting: Chan[str] = Chan(1)

        async def awaits() -> str:
            await awaiting.asend("awaiting")
            try:
                await task
            except TaskLostError:
                return "lost"
            return "ended"

        awaiter = rt.spawn(awaits)
        assert awaiting.recv(DUE) == "awaiting"
        task.kill()
        assert awaiter.wait(DUE) == "lost"

    def test_its_done_channel_gets_its_end(self, rt: Runtime, deaf: Deaf) -> None:
        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(deaf, name="deaf", done=done)
        assert deaf.entered.wait(DUE)
        task.kill()
        end = done.recv(DUE)
        assert (end.task_id, end.name, end.result) == (task.id, "deaf", None)
        assert isinstance(end.error, TaskLostError)

    def test_its_end_functions_are_called(self, rt: Runtime, deaf: Deaf) -> None:
        ends: list[TaskDone] = []
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        task._on_end(ends.append)
        task.kill()
        assert len(ends) == 1
        assert isinstance(ends[0].error, TaskLostError)

    def test_a_cancel_past_its_timeout_loses_it_the_same_way(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(deaf, done=done)
        assert deaf.entered.wait(DUE)
        task.cancel(0).join(DUE)
        assert task.lost and not task.alive()
        assert isinstance(done.recv(DUE).error, TaskLostError)

    def test_a_tighter_cancel_is_the_one_sent_and_logged(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        """The cancel whose deadline came first, with it: never the first
        cancel with a later one's deadline."""
        task = rt.spawn(deaf, name="deaf")
        assert deaf.entered.wait(DUE)
        task.cancel(FlatTimeout(60.0))
        task.cancel(ReducedTimeout(DUE))
        sent = task._t.cancel_to_send()  # Private: what a crossing sends
        assert sent is not None and isinstance(sent.policy, ReducedTimeout)
        assert 0 < seconds(sent)[0] <= DUE
        assert task.cancel(0).join(DUE)
        assert (
            call(
                "task overran its cancel",
                extra={"task_id": task.id, "task_name": "deaf", "timeout": 0},
            )
            in rt.lg.warning.mock_calls
        )

    def test_one_lost_meanwhile_is_not_waited_for(
        self, rt: Runtime, deaf: Deaf, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """By the runtime's join(), whose cancel kills nothing."""
        waiting = threading.Event()
        ended_by = rt._ended_by  # Private: join()'s wait for a task

        def waits(t: Any, end_by: float) -> bool:
            waiting.set()
            return ended_by(t, end_by)

        monkeypatch.setattr(rt, "_ended_by", waits)
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        rt.cancel(math.inf)
        waiter = threading.Thread(target=rt.join, args=(DUE * 4,))
        waiter.start()
        try:
            assert waiting.wait(DUE)
            task.kill()
            waiter.join(DUE)
            assert not waiter.is_alive() and not deaf.returned.is_set()
        finally:
            deaf.release.set()
            waiter.join(DUE)

    def test_its_done_channel_hears_how_its_call_ended_after_all(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        """A second TaskDone, for whoever listens; the runtime's stays the first."""
        done: Chan[TaskDone] = Chan(2)
        ends: list[TaskDone] = []
        task = rt.spawn(deaf, name="deaf", done=done)
        assert deaf.entered.wait(DUE)
        task._on_end(ends.append)
        with FakeClock(modules=END_CLOCKS) as clock:
            task.kill()
            lost = done.recv(DUE)
            assert isinstance(lost.error, TaskLostError) and lost.overdue is None
            clock.sleep(2.5)
            deaf.release.set()
            late_end = TaskDone(task.id, "deaf", "late", None, 2.5, cancelled=True)
            assert done.recv(DUE) == late_end
        assert len(ends) == 1  # told of the loss, and of nothing after
        late: list[TaskDone] = []
        task._on_end(late.append)  # at once: it has ended
        assert late[0].result is None
        assert isinstance(late[0].error, TaskLostError)

    def test_its_done_channel_hears_what_its_call_raised_after_all(
        self, rt: Runtime
    ) -> None:
        entered, release = threading.Event(), threading.Event()

        def fails_late() -> None:
            entered.set()
            release.wait(DUE * 2)
            raise OSError("no disk")

        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(fails_late, done=done)
        assert entered.wait(DUE)
        task.kill()
        assert isinstance(done.recv(DUE).error, TaskLostError)
        release.set()
        end = done.recv(DUE)
        assert end.task_id == task.id and isinstance(end.error, OSError)
        rt.lg.warning.assert_called_once()  # "task lost": the late failure is not logged

    def test_a_call_that_ends_as_it_is_lost_is_heard_after_the_loss(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        """An end function lets the call end, before the loss is sent."""
        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(deaf, done=done)
        assert deaf.entered.wait(DUE)

        def release(_: TaskDone) -> None:
            deaf.release.set()
            task._t.join(DUE)  # Private: the thread itself, until it has finished

        task._on_end(release)
        task.kill()
        assert isinstance(done.recv(DUE).error, TaskLostError)
        assert done.recv(DUE).result == "late"

    def test_a_call_that_ends_as_it_is_lost_keeps_its_outcome_for_its_hooks(
        self, rt: Runtime
    ) -> None:
        """One still to read it as the loss has been reported."""
        entered, release = threading.Event(), threading.Event()
        in_hook, reported = threading.Event(), threading.Event()
        waited: list[bool] = []  # checked at the end: what a hook raises is logged
        read: list[BaseException | None] = []

        def fails_late() -> None:
            entered.set()
            release.wait(DUE)
            raise OSError("no disk")

        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(fails_late, done=done)

        def hook() -> None:
            in_hook.set()
            waited.append(reported.wait(DUE))
            read.append(task._t.exception)  # Private: its call's outcome

        def ends_meanwhile(_: TaskDone) -> None:
            release.set()
            waited.append(in_hook.wait(DUE))

        task._when_returned(hook)  # Private
        task._on_end(ends_meanwhile)
        assert entered.wait(DUE)
        task.kill()
        reported.set()
        errors = [done.recv(DUE).error, done.recv(DUE).error]
        assert isinstance(errors[0], TaskLostError)
        assert isinstance(errors[1], OSError) and read == [errors[1]]
        assert waited == [True, True]

    def test_a_loss_that_waits_for_room_is_heard_before_how_its_call_ended(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        """The loss is the held loop's to send, as room comes and the call ends."""
        held, let_go = threading.Event(), threading.Event()

        async def hold() -> None:
            held.set()
            let_go.wait(DUE)

        done: Chan[TaskDone] = Chan(1)
        done.send(TaskDone(0, None, None, None))  # full
        task = rt.spawn(deaf, done=done)
        rt.spawn(hold)
        try:
            assert deaf.entered.wait(DUE) and held.wait(DUE)
            task.kill()
            assert done.recv(DUE).task_id == 0  # room
            deaf.release.set()
            task._t.join(DUE)  # Private: the thread itself, until it has finished
        finally:
            let_go.set()
        assert isinstance(done.recv(DUE).error, TaskLostError)
        assert done.recv(DUE).result == "late"

    def test_without_a_done_channel_what_it_does_later_reaches_nobody(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        task = rt.spawn(deaf)
        assert deaf.entered.wait(DUE)
        task.kill()
        deaf.release.set()
        assert deaf.returned.wait(DUE)
        task._t.join(DUE)  # Private: the thread itself, until it has finished
        with pytest.raises(TaskLostError):
            task.wait(0)

    def test_a_scope_lets_go_of_it(self, rt: Runtime, deaf: Deaf) -> None:
        scope = Scope(rt)
        task = rt.spawn(deaf, scope=scope)
        assert deaf.entered.wait(DUE)
        task.kill()
        assert scope.tasks == ()
        assert scope.cancel().join(DUE) is True


class TestAnInterruptAsOneIsLost:
    """Raised by an end function, on the main thread: the other tasks are lost
    all the same, and it is raised after."""

    @pytest.fixture
    def tasks(self, rt: Runtime, deaf: Deaf) -> tuple[Task, Task]:
        """Two tasks told to stop and deaf to it, the first interrupting."""
        first, second = self._spawn(rt, deaf)
        first.cancel()
        second.cancel()
        return first, second

    def _spawn(
        self, rt: Runtime, deaf: Deaf, scope: Scope | None = None
    ) -> tuple[Task, Task]:
        """Two deaf tasks, the first interrupting as it ends."""
        other = Deaf()
        other.release = deaf.release
        first, second = (rt.spawn(fn, scope=scope) for fn in (deaf, other))
        assert deaf.entered.wait(DUE) and other.entered.wait(DUE)

        def interrupt(_: TaskDone) -> None:
            raise KeyboardInterrupt

        first._on_end(interrupt)
        return first, second

    def test_in_a_scope(self, rt: Runtime, deaf: Deaf) -> None:
        scope = Scope(rt)
        tasks = self._spawn(rt, deaf, scope)
        with pytest.raises(KeyboardInterrupt):
            scope.kill()
        assert all(task.lost and not task.alive() for task in tasks)

    def test_in_the_runtimes_kill(self, rt: Runtime, tasks: tuple[Task, Task]) -> None:
        with pytest.raises(KeyboardInterrupt):
            rt.kill()
        assert all(task.lost and not task.alive() for task in tasks)

    def test_in_a_kill_and_a_join_waits_for_an_async_task_after(
        self, deaf: Deaf, swallows: Swallows
    ) -> None:
        """A thread is lost at once; an async task, given kill_timeout, is
        waited for by the join that follows the interrupt."""

        def interrupt(_: TaskDone) -> None:
            swallows.release()
            raise KeyboardInterrupt

        with Runtime(MagicMock(), local_config(kill_timeout=DUE)) as rt:
            thread, other = rt.spawn(deaf), rt.spawn(swallows.run)
            assert deaf.entered.wait(DUE) and swallows.entered.wait(DUE)
            thread._on_end(interrupt)
            with pytest.raises(KeyboardInterrupt):
                rt.kill()
            assert thread.lost and not thread.alive()
            assert rt.join(DUE)
            assert not other.lost and not other.alive()

    def test_in_a_kill_whose_join_still_sends_the_pending_ends(
        self, rt: Runtime, tasks: tuple[Task, Task]
    ) -> None:
        with pytest.MonkeyPatch.context() as patch:
            drain = MagicMock()
            patch.setattr(rt._delivery, "drain", drain)  # Private: the wait for them
            with pytest.raises(KeyboardInterrupt):
                rt.kill()
            assert rt.join(DUE)
        assert all(task.lost and not task.alive() for task in tasks)
        drain.assert_called_once()


class TestAGroupWithALostTask:
    def test_its_wait_ends_and_raises_the_lost_error(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        """Lost is no failure: the others are not cancelled for it."""
        group = Group(rt)
        other = group.spawn(lambda: "fine")
        task = group.spawn(deaf)
        assert deaf.entered.wait(DUE)
        task.kill()
        with pytest.raises(TaskLostError, match=f"task {task.id} "):
            group.wait(DUE)
        assert other.wait(DUE) == "fine"

    def test_one_that_raises_as_it_is_lost_is_no_failure_either(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        entered, release = threading.Event(), threading.Event()

        def fails_late() -> None:
            entered.set()
            release.wait(DUE)
            raise OSError("no disk")

        group = Group(rt)
        task, other = group.spawn(fails_late), group.spawn(deaf)
        assert entered.wait(DUE) and deaf.entered.wait(DUE)

        raised: list[BaseException | None] = []

        def raise_now(*_: Any, **__: Any) -> None:
            """As the loss is logged, before the group's end hook."""
            release.set()
            task._t.join(DUE)  # Private: its thread, until the function raised
            raised.append(task._t.exception)

        rt.lg.warning.side_effect = raise_now
        task.kill()
        assert [type(error) for error in raised] == [OSError]
        assert not other._t.stop.is_set()  # Private: not cancelled
        assert group.spawn(lambda: "fine").wait(DUE) == "fine"


class TestAPoolWithALostTask:
    def test_its_slot_is_kept_until_its_function_returns(
        self, rt: Runtime, deaf: Deaf
    ) -> None:
        """The limit bounds what runs, lost or not."""
        pool = Pool(rt, limit=1)
        task = pool.spawn(deaf)
        assert deaf.entered.wait(DUE)
        task.kill()
        assert task.lost
        after = pool.spawn(lambda: "next")
        with pytest.raises(TimeoutError):
            after.wait_accepted(0)  # pending: the lost task's function runs
        deaf.release.set()
        assert after.wait(DUE) == "next"

    def test_a_task_that_ends_frees_its_slot_before_a_wait_sees_the_end(
        self, rt: Runtime
    ) -> None:
        pool = Pool(rt, limit=1)
        assert pool.spawn(lambda: None).join(DUE)
        pool.spawn(lambda: None).wait_accepted(0)  # placed as it is spawned


class Swallows:
    """An async function that swallows every interruption until released,
    then returns "late"."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._released: asyncio.Event | None = None

    async def run(self) -> str:
        self._loop, self._released = asyncio.get_running_loop(), asyncio.Event()
        self.entered.set()
        while not self._released.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await self._released.wait()
        return "late"

    def release(self) -> None:
        if self._loop is not None and self._released is not None:
            with contextlib.suppress(RuntimeError):  # its loop has stopped
                self._loop.call_soon_threadsafe(self._released.set)


@pytest.fixture
def swallows() -> Iterator[Swallows]:
    """A function no hard stop ends, released as the test ends."""
    fn = Swallows()
    yield fn
    fn.release()


class TestAnAsyncTaskLost:
    """One still running after its hard stop is lost, as a thread is."""

    @pytest.fixture
    def rt(self) -> Iterator[Runtime]:
        """A runtime whose hard stops are given no time: what one did not
        end at once is lost."""
        runtime = Runtime(MagicMock(), local_config(kill_timeout=0))
        runtime.start()
        yield runtime
        runtime.cancel().join()

    def test_one_that_swallows_its_kill_has_ended_with_a_lost_error(
        self, rt: Runtime, swallows: Swallows
    ) -> None:
        task = rt.spawn(swallows.run, name="deaf")
        assert swallows.entered.wait(DUE)
        assert task.kill().join(DUE)
        assert task.lost and not task.alive()
        with pytest.raises(TaskLostError):
            task.wait(0)
        rt.lg.warning.assert_called_once_with(
            "task lost", extra={"task_id": task.id, "task_name": "deaf"}
        )

    def test_its_done_channel_gets_its_end_then_how_its_call_ended(
        self, rt: Runtime, swallows: Swallows
    ) -> None:
        done: Chan[TaskDone] = Chan(2)
        task = rt.spawn(swallows.run, name="deaf", done=done)
        assert swallows.entered.wait(DUE)
        task.kill()
        end = done.recv(DUE)
        assert end.task_id == task.id and isinstance(end.error, TaskLostError)
        swallows.release()
        late = done.recv(DUE)
        assert (late.task_id, late.result) == (task.id, "late")

    def test_a_cancel_past_its_timeout_loses_it_and_raises_for_nothing(
        self, rt: Runtime, swallows: Swallows
    ) -> None:
        task = rt.spawn(swallows.run, name="deaf")
        assert swallows.entered.wait(DUE)
        assert task.cancel(0).join(DUE)
        assert task.lost and not task.alive()
        named = {"task_id": task.id, "task_name": "deaf"}
        assert rt.lg.warning.mock_calls == [
            call("task overran its cancel", extra=named | {"timeout": 0}),
            call("task lost", extra=named),
        ]
        task.cancel(0)  # nothing left of it
        assert len(rt.lg.warning.mock_calls) == 2

    def test_shutdown_loses_it_and_raises_for_nothing(
        self, rt: Runtime, swallows: Swallows
    ) -> None:
        task = rt.spawn(swallows.run)
        assert swallows.entered.wait(DUE)
        rt.cancel(0).join()
        assert task.lost
        with pytest.raises(RuntimeError, match="runtime is not running"):
            rt.spawn(swallows.run)

    def test_a_scope_lets_go_of_it(self, rt: Runtime, swallows: Swallows) -> None:
        with Scope(rt) as scope:
            task = rt.spawn(swallows.run, scope=scope)
            assert swallows.entered.wait(DUE)
            scope.cancel(0)  # killed at once: leaving waits until it is lost
        assert task.join(DUE)
        assert task.lost and scope.tasks == ()


def test_one_killed_has_its_cancels_kill_timeout_to_end(swallows: Swallows) -> None:
    """Not the config's, which would hold the join past DUE."""
    with Runtime(MagicMock(), local_config(kill_timeout=10 * DUE)) as rt:
        task = rt.spawn(swallows.run)
        assert swallows.entered.wait(DUE)
        assert task.cancel(FlatTimeout(0.0, kill_timeout=0.0)).join(DUE)
        assert task.lost


class TestATaskItsHardStopEnded:
    def test_it_is_not_lost(self, rt: Runtime) -> None:
        """The settle time passes for none that ended within it."""
        entered = threading.Event()

        async def parks() -> None:
            entered.set()
            await asyncio.Event().wait()

        task = rt.spawn(parks)
        assert entered.wait(DUE)
        assert task.kill().join(DUE)
        assert not task.lost
        with pytest.raises(StoppedError):
            task.wait(0)
        rt.lg.warning.assert_not_called()


class Called:
    """A function that notes it was called."""

    def __init__(self) -> None:
        self.called = threading.Event()

    def __call__(self) -> None:
        self.called.set()

    async def run(self) -> None:
        self.called.set()


class TestATaskKilledBeforeItsCallBegins:
    """It never ran, so it cannot have failed to comply: it ends as stopped
    at once, is never lost, and its call never begins."""

    @pytest.fixture
    def rt(self) -> Iterator[Runtime]:
        """A runtime whose hard stops are given no time."""
        runtime = Runtime(MagicMock(), local_config(kill_timeout=0))
        runtime.start()
        yield runtime
        runtime.cancel().join()

    def test_a_thread_task_its_thread_has_not_started_yet(self, rt: Runtime) -> None:
        reached, release, fn = threading.Event(), threading.Event(), Called()
        ran = threading.Event()
        run = _ThreadTask._run

        def held(task: _ThreadTask) -> None:
            reached.set()
            release.wait(DUE)
            try:
                run(task)
            finally:
                ran.set()

        with pytest.MonkeyPatch.context() as patch:
            # Private: the thread's start, held before its call can begin
            patch.setattr(_ThreadTask, "_run", held)
            task = rt.spawn(fn)
            assert reached.wait(DUE)
            task.kill()
            try:
                with pytest.raises(StoppedError):
                    task.wait(DUE)
                assert not task.lost
            finally:
                release.set()
        # The kill ended it: the runner, released, must still not call it
        assert ran.wait(DUE)
        assert task.join(DUE)
        assert not fn.called.is_set()
        rt.lg.warning.assert_not_called()

    def test_its_arguments_are_freed_past_the_start_lock(self, rt: Runtime) -> None:
        """A finalizer the kill's release of the arguments runs may start or
        kill a task: the lock that takes is free by then."""
        reached, release, seen = threading.Event(), threading.Event(), []
        run = _ThreadTask._run

        def held(task: _ThreadTask) -> None:
            reached.set()
            release.wait(DUE)
            run(task)

        with pytest.MonkeyPatch.context() as patch:
            # Private: the thread's start, held before its call can begin
            patch.setattr(_ThreadTask, "_run", held)
            task = rt.spawn(print, Finalized(seen))
            assert reached.wait(DUE)
            try:
                task.kill()
            finally:
                release.set()
        assert seen == [False]

    def test_a_process_task_its_child_has_not_started_yet(self, rt: Runtime) -> None:
        reached, release, ran = threading.Event(), threading.Event(), threading.Event()
        start = _ProcessTask._start

        def held(task: _ProcessTask) -> None:
            reached.set()
            release.wait(DUE)
            try:
                start(task)
            finally:
                ran.set()

        with pytest.MonkeyPatch.context() as patch:
            # Private: the thread that starts the child, held before it does
            patch.setattr(_ProcessTask, "_start", held)
            task = rt.spawn(os.getpid, target=Target.ISOLATED)
            assert reached.wait(DUE)
            task.kill()
            try:
                with pytest.raises(StoppedError):
                    task.wait(DUE)
                assert not task.lost
            finally:
                release.set()
        # The kill ended it: the starter, released, must still start no child
        assert ran.wait(DUE)
        assert task.join(DUE)
        rt.lg.warning.assert_not_called()

    def test_an_async_task_behind_a_held_loop(self, rt: Runtime) -> None:
        holding, release, fn = threading.Event(), threading.Event(), Called()

        async def holds_the_loop() -> None:
            holding.set()
            release.wait(DUE)  # blocks the loop on purpose

        holder = rt.spawn(holds_the_loop)
        try:
            assert holding.wait(DUE)
            task = rt.spawn(fn.run)
            task.kill()
            with pytest.raises(StoppedError):
                task.wait(DUE)
            assert not task.lost
            # Ended for every waiter alike, though the loop has not run yet
            assert task.join(0)
            assert not task.alive()
        finally:
            release.set()
        assert holder.join(DUE)
        assert task.join(DUE)
        assert not fn.called.is_set()
        rt.lg.warning.assert_not_called()

    def test_a_scheduler_job_behind_a_held_loop(self) -> None:
        holding, release = threading.Event(), threading.Event()

        async def holds_the_loop() -> None:
            holding.set()
            release.wait(DUE)  # blocks the loop, and the scheduler served on it

        # A real logger: a Scheduler refuses a mock
        with Runtime(quiet_lg(), local_config(kill_timeout=0)) as rt:
            sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=TaskKind.LOOP)
            holder = rt.spawn(holds_the_loop)
            try:
                assert holding.wait(DUE)
                task = sched.spawn(os.getpid)
                task.kill()
                with pytest.raises(StoppedError):
                    task.wait(DUE)
                assert not task.lost
            finally:
                release.set()
            assert holder.join(DUE)


def test_the_lost_error_names_its_task_across_a_pickle() -> None:
    error = pickle.loads(pickle.dumps(TaskLostError(7)))
    assert error.task_id == 7
    assert str(error) == "task 7 was lost: still running after its hard stop"
