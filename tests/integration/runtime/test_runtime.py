# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for the Runtime and its tasks: on the loop, on threads, ids, and stop."""

import asyncio
import contextlib
import contextvars
import gc
import math
import signal
import sys
import threading
import time
import traceback
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import make_dataclass
from typing import Any
from unittest.mock import ANY, MagicMock, call

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    Runtime,
    Scope,
    StoppedError,
    StopSignal,
    Task,
    TaskDone,
    TaskLostError,
    TaskState,
    this_task,
    uninterrupted,
)
from appinfra.runtime.core.cancel.timeout import (
    FlatTimeout,
    ReducedTimeout,
    TimeoutPolicy,
)
from appinfra.runtime.core.delivery import Delivery
from appinfra.runtime.core.loop import LoopHost, _LoopTask
from appinfra.runtime.core.shutdown import STAGE_TIMEOUT
from appinfra.runtime.core.task import _STARTING, _Task
from appinfra.testing import FakeClock
from tests.helpers.loop_clock import hold_clock, record_settles, settled
from tests.helpers.reach import seconds
from tests.helpers.runtime import local_config

# Where stop() reads the clock: its budget, the tasks' deadlines, its waits
STOP_CLOCKS = [
    "appinfra.runtime.core.base",
    "appinfra.runtime.core.cancel.tree",
    "appinfra.runtime.core.shutdown",
]


class Parked:
    """An async function that waits on an event nothing sets; notes how it ends."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.cancelled = False
        self.stop: StopSignal | None = None

    async def run(self) -> None:
        self.stop = this_task().stop
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class HoldsCancel:
    """When cancelled, returns only once *release* is set; blocks the loop."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    async def run(self) -> None:
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.release.wait(10.0)  # blocks the loop on purpose


class JoinsItsWorkerOnCancel:
    """Runs a worker thread that waits on its stop and, cancelled, waits for
    that thread before letting the cancel through."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.work: StopSignal | None = None

    async def run(self) -> None:
        self.work = this_task().stop
        worker = threading.Thread(target=self.work.wait, daemon=True)
        worker.start()
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.to_thread(worker.join)
            raise


class WaitsOnAThread:
    """Hands the wait for its stop to a thread."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.work: StopSignal | None = None

    async def run(self) -> None:
        self.work = this_task().stop
        self.entered.set()
        await asyncio.to_thread(self.work.wait)


async def _park() -> None:
    await asyncio.Event().wait()


def _waits_for_stop() -> StopSignal:
    stop = this_task().stop
    stop.wait()
    return stop


class WaitsForStop:
    """_waits_for_stop() that notes it has begun: a task stopped before its
    call begins skips the call, so a test that reads the returned stop waits
    for *entered* before it cancels or stops."""

    def __init__(self) -> None:
        self.entered = threading.Event()

    def __call__(self) -> StopSignal:
        self.entered.set()
        return _waits_for_stop()


class IgnoresItsStop:
    """Runs until *release* is set, whatever its stop says; notes it has
    begun, so a test cancels or stops it only once it runs."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self) -> bool:
        self.entered.set()
        return self.release.wait(10.0)


def _boom() -> None:
    raise ValueError("boom")


class _HeldReport:
    """An end function that holds its task's end report until *release*."""

    def __init__(self) -> None:
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, _: TaskDone) -> None:
        self.entered.set()
        self.release.wait(10.0)

    def release_as_waited_for(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Release it once *rt*'s shutdown waits for it, or has closed *rt*."""
        wait_for, close = rt._delivery._reported.wait_for, rt._close  # Private

        def waiting(*args: object) -> bool:
            self.release.set()
            return wait_for(*args)

        def closing(took: dict[str, float]) -> None:
            close(took)
            self.release.set()  # the failure path: too late for its end

        monkeypatch.setattr(rt._delivery._reported, "wait_for", waiting)
        monkeypatch.setattr(rt, "_close", closing)


def _dropped(t: Task) -> object:
    """The warning that *t*'s end was dropped."""
    extra = {"task_id": t.id, "task_name": t.name, "exception": ANY}
    return call("task end not delivered", extra=extra)


class _Held:
    """A call's argument, its release seen through a weakref."""


class _UnformattableName(str):
    """A name that raises where it is formatted."""

    def __format__(self, spec: str) -> str:
        raise ValueError("cannot format")


def _raises_stopped_error() -> None:
    raise StoppedError("not a stop")


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> list[BaseException]:
    """Errors reported through threading.excepthook, kept instead of printed."""
    errors: list[BaseException] = []
    monkeypatch.setattr(threading, "excepthook", lambda a: errors.append(a.exc_value))
    return errors


async def _async_boom() -> None:
    raise ValueError("boom")


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(MagicMock(), local_config())
    runtime.start()
    yield runtime
    runtime.cancel().join()


def _wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll *condition* until it holds; False once *timeout* passes. For changes
    that no event signals."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def _tracked(rt: Runtime, t: Task) -> bool:
    """True while the runtime holds *t*, for its stop(): until it ends."""
    return t.id in rt._tree._tasks  # Private: the tasks still running


def _hold_loop(rt: Runtime) -> threading.Event:
    """Block the runtime's loop until the returned event is set. Returns once
    the loop is blocked, so what is scheduled next runs in a later iteration,
    in the order scheduled."""
    held, release = threading.Event(), threading.Event()

    async def hold() -> None:
        held.set()
        release.wait(5.0)  # blocks the loop on purpose

    rt.spawn(hold).detach()
    assert held.wait(5.0)
    return release


class TestLoopTask:
    """An async function as a task on the runtime's loop."""

    def test_the_loop_thread_starts_with_the_first_async_task(self, rt):
        """A runtime running thread tasks only has no loop thread."""

        async def on_loop() -> threading.Thread:
            return threading.current_thread()

        rt.spawn(lambda: None).wait(timeout=5.0)
        assert rt._host._thread is None  # Private: the loop's thread, none yet
        thread = rt.spawn(on_loop).wait(timeout=5.0)
        assert thread.name == "appinfra-rt-loop"
        assert rt._host._thread is thread

    def test_many_tasks_share_the_loop_thread(self, rt):
        rt.spawn(Parked().run).cancel()  # the loop thread starts with the first
        # A set, not a count: a thread an earlier test left may end meanwhile
        threads_before = set(threading.enumerate())
        fns = [Parked() for _ in range(50)]
        task_ids = [rt.spawn(fn.run) for fn in fns]

        assert all(fn.entered.wait(timeout=5.0) for fn in fns)
        assert set(threading.enumerate()) <= threads_before
        for t in task_ids:
            t.cancel()
            with pytest.raises(StoppedError):
                t.wait(timeout=5.0)

    def test_it_runs_on_the_loop_thread_with_its_args(self, rt):
        """Every async task runs on the one loop thread, not the caller's."""

        async def where(x: int) -> tuple[threading.Thread, int]:
            return threading.current_thread(), x

        first, x = rt.spawn(where, 21).wait(timeout=5.0)
        second, _ = rt.spawn(where, 0).wait(timeout=5.0)
        assert x == 21
        assert first is second
        assert first is not threading.current_thread()

    def test_an_object_whose_call_is_async_runs_on_the_loop(self, rt):
        """Its call makes a coroutine, awaited on the loop as a coroutine
        function's is: not a result left un-awaited on a thread."""

        class Where:
            async def __call__(self, x: int) -> tuple[threading.Thread, int]:
                return threading.current_thread(), x

        async def where() -> threading.Thread:
            return threading.current_thread()

        thread, x = rt.spawn(Where(), 21).wait(timeout=5.0)
        assert x == 21
        assert thread is rt.spawn(where).wait(timeout=5.0)

    def test_an_async_generator_function_is_refused(self, rt):
        """Its call makes an iterator, no result a task could end with."""

        async def ticks() -> AsyncIterator[int]:
            yield 1

        with pytest.raises(TypeError, match="async generator"):
            rt.spawn(ticks)

    def test_cancel_cancels_it_and_sets_its_stop(self, rt):
        fn = Parked()
        t = rt.spawn(fn.run)
        assert fn.entered.wait(timeout=5.0)

        t.cancel()

        with pytest.raises(StoppedError):  # it produced no result
            t.wait(timeout=5.0)
        assert fn.cancelled
        assert fn.stop is not None and fn.stop.is_set()

    def test_a_failure_fails_that_task_only(self, rt):
        other = Parked()
        other_task_id = rt.spawn(other.run)
        assert other.entered.wait(timeout=5.0)

        with pytest.raises(ValueError, match="boom"):
            rt.spawn(_async_boom).wait(timeout=5.0)
        assert other_task_id.alive()

    @pytest.mark.parametrize("exc_type", [SystemExit, KeyboardInterrupt])
    def test_an_exit_fails_that_task_only(self, rt, exc_type):
        """asyncio re-raises SystemExit and KeyboardInterrupt out of the loop,
        which would end every task on it; only the one task fails."""

        async def exits() -> None:
            raise exc_type()

        other = Parked()
        other_task_id = rt.spawn(other.run)
        assert other.entered.wait(timeout=5.0)

        with pytest.raises(exc_type):
            rt.spawn(exits).wait(timeout=5.0)
        assert other_task_id.alive()
        # The loop runs on: a task spawned after it still runs
        later = Parked()
        rt.spawn(later.run)
        assert later.entered.wait(timeout=5.0)

    def test_cancel_right_after_spawn_ends_it(self, rt):
        """Whether or not the task has begun when the cancel lands, it ends."""
        for _ in range(20):
            t = rt.spawn(Parked().run)
            t.cancel()
            with pytest.raises(StoppedError):
                t.wait(timeout=5.0)

    def test_a_task_cancelled_before_its_first_step_never_runs(self, rt):
        release = _hold_loop(rt)
        fn = Parked()
        try:
            t = rt.spawn(fn.run)  # its creation is queued behind the hold
            t.cancel()
        finally:
            release.set()
        with pytest.raises(StoppedError):
            t.wait(timeout=5.0)
        assert not fn.entered.is_set()

    def test_wait_on_the_loop_is_refused(self, rt):
        """Waiting on the loop thread would block every task on it."""
        target = rt.spawn(Parked().run)

        async def waits() -> None:
            target.wait(timeout=2.0)

        with pytest.raises(RuntimeError, match="block"):
            rt.spawn(waits).wait(timeout=5.0)

    def test_waiting_on_a_running_thread_task_on_the_loop_is_refused(self, rt):
        """Joining the thread would block every task on the loop."""
        release = threading.Event()
        target = rt.spawn(release.wait, 10.0)

        async def waits() -> None:
            target.wait(timeout=1.0)  # unrefused, it blocks the loop for 1 s

        try:
            with pytest.raises(RuntimeError, match="block"):
                rt.spawn(waits).wait(timeout=5.0)
        finally:
            release.set()
        assert target.wait(timeout=5.0) is True

    def test_an_ended_thread_task_is_collected_on_the_loop(self, rt):
        target = rt.spawn(lambda: 42)
        assert _wait_until(lambda: not target.alive())

        async def collects() -> int:
            return target.wait(timeout=0)

        assert rt.spawn(collects).wait(timeout=5.0) == 42

    def test_waits_that_time_out_leave_nothing_behind(self, rt):
        """Polling a long-running task must not grow it by one waiter per poll."""
        fn = Parked()
        t = rt.spawn(fn.run)
        assert fn.entered.wait(5.0)
        for _ in range(100):
            with pytest.raises(TimeoutError):
                t.wait(timeout=0)
        assert _wait_until(lambda: not t._t._waiters)  # Private: registered waits

    def test_a_task_ending_after_a_wait_gave_up_ends_on_its_own(self, rt):
        fn = HoldsCancel()
        t = rt.spawn(fn.run)
        assert fn.entered.wait(5.0)
        t.cancel()
        with pytest.raises(TimeoutError):
            t.wait(timeout=0)
        assert t.alive()

        fn.release.set()

        t.wait(timeout=5.0)


class TestThreadTask:
    """A function as a task on a thread of its own."""

    def test_it_runs_on_a_thread_of_its_own_with_its_args(self, rt):
        """Neither the caller's thread nor the loop's."""

        async def on_loop() -> threading.Thread:
            return threading.current_thread()

        def where(x: int) -> tuple[threading.Thread, int]:
            return threading.current_thread(), x

        loop_thread = rt.spawn(on_loop).wait(timeout=5.0)
        thread, x = rt.spawn(where, 21).wait(timeout=5.0)
        assert x == 21
        assert thread not in (threading.current_thread(), loop_thread)

    def test_its_thread_name_carries_its_id(self, rt):
        """A thread dump ties the thread to the task's log records."""
        t = rt.spawn(lambda: threading.current_thread().name)
        assert t.wait(timeout=5.0) == f"appinfra-rt-{t.id}"

    def test_cancel_sets_its_stop(self, rt):
        fn = WaitsForStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        t.cancel()
        assert t.wait(timeout=5.0).is_set()

    def test_a_failure_comes_back_from_wait(self, rt):
        with pytest.raises(ValueError, match="boom"):
            rt.spawn(_boom).wait(timeout=5.0)

    def test_the_failure_it_keeps_holds_nothing_of_the_call(self, rt):
        """The failure's traceback reaches the runner's frame through its
        callee's: with the task still held, an argument the callee let go of
        is freed."""

        def drops(held: _Held) -> None:
            del held
            raise ValueError("boom")

        held = _Held()
        freed = weakref.ref(held)
        t = rt.spawn(drops, held)
        del held
        with pytest.raises(ValueError, match="boom"):
            t.wait(timeout=5.0)
        assert _wait_until(lambda: freed() is None)

    def test_its_start_calls_no_python_code_under_the_start_lock(self, rt, monkeypatch):
        """A Python call is where a pending GC pass runs, and with it any
        finalizer: one that starts or kills a task would deadlock on the lock."""
        is_set, seen = StopSignal.is_set, []

        def recorded(signal: StopSignal) -> bool:
            if sys._getframe(1).f_code is _Task._start_call.__code__:  # Private
                seen.append(_STARTING.locked())  # Private
            return is_set(signal)

        monkeypatch.setattr(StopSignal, "is_set", recorded)
        rt.spawn(int).wait(timeout=5.0)
        assert seen == [False]

    def test_an_ended_task_is_collected_before_its_thread_finishes(
        self, rt, monkeypatch
    ):
        """Once the runtime has recorded the end, wait() collects the outcome,
        even while the task's thread has not yet run its last line."""
        in_window, release = threading.Event(), threading.Event()
        real_on_end = rt._end_hook  # Private: what every task reports its end to

        def on_end_then_hold(task: object) -> None:
            real_on_end(task)
            in_window.set()
            release.wait(10.0)  # holds the thread after the end is recorded

        monkeypatch.setattr(rt, "_end_hook", on_end_then_hold)
        t = rt.spawn(lambda: 42)
        try:
            assert in_window.wait(5.0)
            assert not t.alive()
            assert t.wait(timeout=0) == 42
        finally:
            release.set()

    def test_wait_gives_up_on_a_task_that_ignores_its_stop(self, rt):
        fn = IgnoresItsStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        t.cancel()
        try:
            with pytest.raises(TimeoutError):
                t.wait(timeout=0)
            assert t.alive()
        finally:
            fn.release.set()
        assert t.wait(timeout=5.0) is True

    def test_a_task_waiting_for_itself_is_refused(self, rt):
        me: list[Task] = []
        spawned = threading.Event()

        def waits_for_itself() -> None:
            assert spawned.wait(5.0)
            me[0].wait(timeout=1.0)

        me.append(rt.spawn(waits_for_itself))
        spawned.set()
        with pytest.raises(RuntimeError, match="itself"):
            me[0].wait(timeout=5.0)

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_worker_in_the_tasks_context_waiting_for_it_is_refused(self, rt, on_loop):
        """asyncio.to_thread() copies the task's context to a thread that is
        neither the loop's nor the task's own: the task would wait for the
        worker waiting for it."""
        me: list[Task] = []
        spawned = threading.Event()

        async def awaits_a_worker() -> None:
            assert spawned.wait(5.0)
            await asyncio.to_thread(me[0].wait, 5.0)  # the timeout is the failure path

        def runs_a_loop() -> None:
            asyncio.run(awaits_a_worker())

        me.append(rt.spawn(awaits_a_worker if on_loop else runs_a_loop))
        spawned.set()
        with pytest.raises(RuntimeError, match="itself"):
            me[0].wait(timeout=10.0)


class TestTaskIds:
    def test_task_ids_count_up_and_are_never_reused(self, rt):
        first = rt.spawn(lambda: None)
        first.wait(timeout=5.0)
        second = rt.spawn(lambda: None)
        assert second.id > first.id
        second.wait(timeout=5.0)

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_task_knows_its_own_task_id(self, rt, on_loop):
        async def mine_async() -> int:
            return this_task().id

        def mine() -> int:
            return this_task().id

        t = rt.spawn(mine_async if on_loop else mine)
        assert t.wait(timeout=5.0) == t.id

    def test_this_task_outside_a_task_is_refused(self):
        with pytest.raises(RuntimeError, match="this_task\\(\\) called outside a task"):
            this_task()


class TestHandle:
    """What spawn() returns is the API, and only that."""

    def test_its_public_surface_is_the_api(self):
        public = {name for name in dir(Task) if not name.startswith("_")}
        assert public == {
            "id",
            "name",
            "wait",
            "join",
            "ajoin",
            "wait_accepted",
            "accepted",
            "ended",
            "cancel",
            "kill",
            "alive",
            "lost",
            "state",
            "detach",
            "kind",
            "process",
        }

    def test_it_holds_nothing_but_the_task(self, rt):
        t = rt.spawn(lambda: None)
        with pytest.raises(AttributeError):
            t.id = 7  # type: ignore[misc]
        with pytest.raises(AttributeError):
            t.extra = 1  # type: ignore[attr-defined]
        t.wait(timeout=5.0)

    def test_it_reads_as_its_id_and_state(self, rt):
        release = threading.Event()
        t = rt.spawn(release.wait, 5.0)
        assert repr(t) == f"<Task {t.id} running>"
        release.set()
        t.wait(timeout=5.0)
        assert repr(t) == f"<Task {t.id} ended>"


class TestNames:
    """spawn(name=): who a task is, wherever it shows."""

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_named_task_carries_its_name(self, rt, on_loop):
        """On the handle, its thread or asyncio task, and its repr."""

        async def async_mine() -> str:
            task = asyncio.current_task()
            assert task is not None
            return task.get_name()

        def mine() -> str:
            return threading.current_thread().name

        t = rt.spawn(async_mine if on_loop else mine, name="db")
        assert t.name == "db"
        assert t.wait(timeout=5.0) == f"appinfra-rt-{t.id}-db"
        assert repr(t) == f"<Task {t.id} db ended>"

    def test_an_unnamed_task_has_no_name(self, rt):
        t = rt.spawn(lambda: None)
        assert t.name is None
        t.wait(timeout=5.0)

    def test_its_end_carries_its_name(self, rt):
        done = Chan[TaskDone](1)
        t = rt.spawn(abs, -1, name="db", done=done)
        assert done.recv(timeout=5.0) == TaskDone(t.id, "db", 1, None)

    def test_a_detached_failure_is_logged_with_its_name(self):
        lg = MagicMock()
        with Runtime(lg, local_config()) as rt:
            rt.spawn(_boom, name="db").detach()
            assert _wait_until(lambda: lg.warning.called)
        assert lg.warning.call_args.kwargs["extra"]["task_name"] == "db"

    def test_a_name_of_a_str_subclass_is_taken_as_a_plain_str(self, rt):
        """Formatted on the loop for the asyncio task's name, a subclass that
        raised there would leave a task that never ends."""

        async def returns() -> int:
            return 42

        t = rt.spawn(returns, name=_UnformattableName("db"))
        assert type(t.name) is str
        assert t.name == "db"
        assert t.wait(timeout=5.0) == 42  # the timeout is the failure path

    def test_a_name_that_is_not_a_string_is_refused(self, rt):
        """It travels to whoever receives the end, also to another process."""
        with pytest.raises(TypeError, match="name"):
            rt.spawn(abs, 1, name=7)


_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("_VAR", default="unset")


class TestContext:
    """A task runs in a copy of the spawner's contextvars, as asyncio's
    create_task() and to_thread() do."""

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_task_sees_the_spawners_values_and_keeps_its_own(self, rt, on_loop):
        async def async_reads() -> str:
            seen = _VAR.get()
            _VAR.set("task")
            return seen

        def reads() -> str:
            seen = _VAR.get()
            _VAR.set("task")
            return seen

        reset = _VAR.set("spawner")
        try:
            assert rt.spawn(async_reads if on_loop else reads).wait(5.0) == "spawner"
            assert _VAR.get() == "spawner"  # the task's set stays its own
        finally:
            _VAR.reset(reset)


class TestOutcomes:
    def test_the_runtime_forgets_a_task_as_it_ends(self, rt):
        release = threading.Event()
        t = rt.spawn(release.wait, 5.0)
        assert _tracked(rt, t)
        release.set()
        assert _wait_until(lambda: not _tracked(rt, t))

    def test_every_wait_gets_the_result(self, rt):
        t = rt.spawn(lambda: 42)
        assert t.wait(timeout=5.0) == 42
        assert t.wait(timeout=0) == 42

    def test_every_wait_raises_the_failure(self, rt):
        t = rt.spawn(_boom)
        with pytest.raises(ValueError) as first:
            t.wait(timeout=5.0)
        with pytest.raises(ValueError) as second:
            t.wait(timeout=0)
        assert second.value is first.value

    def test_every_wait_raises_it_from_the_tasks_own_traceback(self, rt):
        """Raised again as is, the stored exception would collect every
        wait's frames, and keep their locals alive."""
        t = rt.spawn(_boom)
        depths = []
        for _ in range(3):
            with pytest.raises(ValueError) as caught:
                t.wait(timeout=5.0)
            depths.append(len(traceback.extract_tb(caught.value.__traceback__)))
        assert depths[0] == depths[1] == depths[2]

    @pytest.mark.parametrize("base", [ValueError, asyncio.CancelledError])
    def test_an_error_that_refuses_a_traceback_is_raised_with_its_own(self, rt, base):
        """As a frozen dataclass does. A CancelledError of the call's own is
        recorded apart from every other error."""
        error = make_dataclass("Frozen", [], bases=(base,), frozen=True)()

        async def fails():
            raise error

        t = rt.spawn(fails)
        assert t.join(5.0) and t.state is TaskState.FAILED
        with pytest.raises(base) as caught:
            t.wait(timeout=0)
        assert traceback.extract_tb(caught.value.__traceback__)[-1].name == "fails"

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_failed_task_leaves_its_arguments_in_no_cycle(self, rt, on_loop):
        """The failure a task keeps refers to none of the runtime's own frames,
        which hold the task: with its end taken, the call's arguments are freed
        at once, not whenever the cyclic GC next runs."""

        async def async_fails(_held: _Held) -> None:
            raise ValueError("boom")

        def fails(_held: _Held) -> None:
            raise ValueError("boom")

        held = _Held()
        freed = weakref.ref(held)
        done: Chan[TaskDone] = Chan(1)
        gc.disable()
        try:
            rt.spawn(async_fails if on_loop else fails, held, done=done)
            del held
            end = done.recv(timeout=5.0)
            assert isinstance(end.error, ValueError)
            del end
            assert _wait_until(lambda: freed() is None), "held by a cycle"
        finally:
            gc.enable()

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_stop_iteration_is_one_runtime_error_however_waited_for(
        self, rt, on_loop
    ):
        """A coroutine turns StopIteration into RuntimeError (PEP 479), and
        asyncio refuses it in a Future: from either kind of task, wait() and
        await raise the same RuntimeError, caused by it."""

        async def async_raises() -> None:
            raise StopIteration

        def raises() -> None:
            raise StopIteration

        t = rt.spawn(async_raises if on_loop else raises)
        with pytest.raises(RuntimeError, match="StopIteration") as waited:
            t.wait(timeout=5.0)

        async def awaits() -> None:
            await asyncio.wait_for(t, 5.0)

        with pytest.raises(RuntimeError, match="StopIteration") as awaited:
            asyncio.run(awaits())
        assert awaited.value is waited.value
        assert isinstance(waited.value.__cause__, StopIteration)

    def test_detaching_an_ended_task_logs_its_failure_once(self):
        lg = MagicMock()
        with Runtime(lg, local_config()) as rt:
            t = rt.spawn(_boom)
            assert _wait_until(lambda: not t.alive())
            lg.warning.assert_not_called()  # not detached as it ended
            t.detach()
            t.detach()
        lg.warning.assert_called_once()

    def test_wait_on_a_detached_task_is_refused(self, rt):
        t = rt.spawn(_waits_for_stop)
        t.detach()
        with pytest.raises(RuntimeError, match="detached"):
            t.wait()
        t.cancel()

    def test_a_detached_failure_is_logged(self):
        lg = MagicMock()
        with Runtime(lg, local_config()) as rt:
            rt.spawn(_boom).detach()
            assert _wait_until(lambda: lg.warning.called)
        lg.warning.assert_called_once()
        args, kwargs = lg.warning.call_args
        assert args[0] == "task failed"
        assert isinstance(kwargs["extra"]["exception"], ValueError)

    def test_a_failure_collected_by_wait_is_not_logged(self):
        lg = MagicMock()
        with Runtime(lg, local_config()) as rt, pytest.raises(ValueError):
            rt.spawn(_boom).wait(timeout=5.0)
        lg.warning.assert_not_called()

    def test_outcomes_stay_to_be_waited_for_after_stop(self):
        fn = WaitsForStop()
        with Runtime(MagicMock(), local_config()) as rt:
            done = rt.spawn(lambda: 42)
            stopped = rt.spawn(fn)
            assert fn.entered.wait(5.0)
            assert _wait_until(lambda: not done.alive())
        assert done.wait(timeout=0) == 42
        assert stopped.wait(timeout=0).is_set()


class TestStops:
    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_task_spawned_by_a_task_is_not_stopped_with_it(self, rt, on_loop):
        """A peer: cancelling a task leaves a task it spawned running."""
        children: list[Task] = []
        child, spawned = WaitsForStop(), threading.Event()

        async def async_parent() -> None:
            children.append(rt.spawn(child))
            spawned.set()
            await asyncio.Event().wait()

        def parent() -> None:
            children.append(rt.spawn(child))
            spawned.set()
            this_task().stop.wait()

        t = rt.spawn(async_parent if on_loop else parent)
        # The child can enter before spawn() returns to the parent: both
        assert spawned.wait(5.0)
        assert child.entered.wait(5.0)

        assert t.cancel().join(5.0)

        assert not children[0]._t.stop.is_set()  # Private: its stop, as it runs
        assert children[0].cancel().wait(timeout=5.0).is_set()

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_task_that_ends_on_its_own_sets_its_stop(self, rt, on_loop):
        """Work the task gave its stop to is told to stop once it ends."""

        async def async_returns() -> StopSignal:
            return this_task().stop

        def returns() -> StopSignal:
            return this_task().stop

        own = rt.spawn(async_returns if on_loop else returns).wait(timeout=5.0)
        assert own.is_set()

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_task_that_returns_after_its_stop_returns_its_value(self, rt, on_loop):
        """The function saw the stop and chose what to return: that is its
        result, not a stop."""
        entered = threading.Event()

        async def async_returns() -> str:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "done"
            return "unreachable"

        def returns() -> str:
            entered.set()
            this_task().stop.wait()
            return "done"

        t = rt.spawn(async_returns if on_loop else returns)
        assert entered.wait(5.0)
        t.cancel()
        assert t.wait(timeout=5.0) == "done"

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_stopped_error_raised_without_a_stop_is_a_failure(self, rt, on_loop):
        """StoppedError ends a task cleanly only when its stop is set;
        raised otherwise, it is the task's failure, kept and raised as is."""
        error = StoppedError("not a stop")

        async def async_raises() -> None:
            raise error

        def raises() -> None:
            raise error

        with pytest.raises(StoppedError) as caught:
            rt.spawn(async_raises if on_loop else raises).wait(timeout=5.0)
        assert caught.value is error

    def test_a_cancelled_error_raised_without_a_stop_is_a_failure(self, rt):
        """On the loop, CancelledError is a stop only when the task's stop is
        set: one the function raises on its own is its failure."""

        async def raises() -> None:
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            rt.spawn(raises).wait(timeout=5.0)

    def test_a_cancelled_error_raised_before_a_stop_stays_a_failure(self, rt):
        """A stop that lands after the function raised, before its end is
        recorded, does not turn the failure into a stop."""

        async def raises_then_is_stopped() -> None:
            # Runs before the task's end is recorded: asyncio schedules that
            # after the raise, behind this
            asyncio.get_running_loop().call_soon(this_task().stop.set)
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            rt.spawn(raises_then_is_stopped).wait(timeout=5.0)

    def test_a_detached_task_failing_with_a_stopped_error_is_logged(self):
        lg = MagicMock()
        with Runtime(lg, local_config()) as rt:
            rt.spawn(_raises_stopped_error).detach()
            assert _wait_until(lambda: lg.warning.called)
        args, _ = lg.warning.call_args
        assert args[0] == "task failed"


class TestStopOrder:
    """A loop task's stop cancels it before it wakes the waits given that stop:
    the cancel lands at the wait, not at an await of the cleanup after it."""

    @pytest.mark.parametrize("stop", [Task.cancel, Task.kill])
    def test_a_stop_on_its_loop_leaves_its_cleanup_alone(
        self, rt: Runtime, stop: Callable[[Task], Task]
    ) -> None:
        parked, cleaned = asyncio.Event(), threading.Event()

        async def waits() -> None:
            parked.set()
            try:
                await Chan[int](0).arecv(stop=this_task().stop)
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        async def stops(t: Task) -> None:
            await parked.wait()
            stop(t)

        t = rt.spawn(waits)
        rt.spawn(stops, t).wait(5.0)
        with pytest.raises(StoppedError):
            t.wait(5.0)
        assert cleaned.is_set()

    def test_a_cancel_before_its_wait_leaves_its_cleanup_alone(
        self, rt: Runtime
    ) -> None:
        busy, release, cleaned = (threading.Event() for _ in range(3))

        async def works_then_waits() -> None:
            busy.set()
            release.wait(5.0)
            try:
                await Chan[int](0).arecv(stop=this_task().stop)
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        t = rt.spawn(works_then_waits)
        assert busy.wait(5.0)
        t.cancel()
        release.set()
        with pytest.raises(StoppedError):
            t.wait(5.0)
        assert cleaned.is_set()

    def test_a_shutdown_sends_the_cancel_first(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parked = Parked()
        waits = rt.spawn(parked.run)._t.stop._waited()  # Private: what wakes the waits
        assert parked.entered.wait(5.0)
        woken: list[bool] = []
        send = _LoopTask._send_cancel

        def sends(t: _LoopTask) -> None:
            woken.append(waits.get())
            send(t)

        monkeypatch.setattr(_LoopTask, "_send_cancel", sends)
        rt.cancel(5.0).join()
        assert woken == [False]


class TestStopInterrupted:
    def test_ctrl_c_before_the_stop_tells_anyone_still_cancels_the_task(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An interrupt can land in the stop's set() once it is marked and
        before its waits are woken: cancel() schedules the cancel all the
        same."""
        real_set, here = StopSignal.set, threading.get_ident()

        def interrupted(stop: StopSignal) -> None:
            """The set, cut off as an interrupt after the mark leaves it."""
            if threading.get_ident() != here:  # the loop's, as the task ends
                return real_set(stop)
            monkeypatch.setattr(StopSignal, "set", real_set)  # this call only
            stop._stopped = True
            raise KeyboardInterrupt

        parked = Parked()
        t = rt.spawn(parked.run)
        assert parked.entered.wait(5.0)
        monkeypatch.setattr(StopSignal, "set", interrupted)
        with pytest.raises(KeyboardInterrupt):
            t.cancel()
        with pytest.raises(StoppedError):
            t.wait(timeout=5.0)
        assert parked.cancelled

    def test_ctrl_c_before_the_stop_is_set_leaves_the_task_running(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An interrupt that lands before the stop is marked stopped nothing:
        the task is not cancelled, which with its stop not set would be
        recorded as a failure. A second cancel() ends it as a stop."""
        real_mark = StopSignal._mark

        def interrupted(stop: StopSignal) -> None:
            """The mark, cut off before it is made."""
            monkeypatch.setattr(StopSignal, "_mark", real_mark)  # this call only
            raise KeyboardInterrupt

        async def noop() -> None:
            return None

        parked = Parked()
        t = rt.spawn(parked.run)
        assert parked.entered.wait(5.0)
        monkeypatch.setattr(StopSignal, "_mark", interrupted)
        with pytest.raises(KeyboardInterrupt):
            t.cancel()
        # Behind anything that cancel() scheduled on the loop
        rt.spawn(noop).wait(timeout=5.0)
        assert not parked.cancelled
        t.cancel()
        with pytest.raises(StoppedError):
            t.wait(timeout=5.0)

    def test_a_second_cancel_leaves_the_handling_of_the_first_alone(
        self, rt: Runtime
    ) -> None:
        """One cancel reaches the function, however often it is asked for:
        what it awaits while it handles that one is not cancelled in turn."""
        entered, handling = threading.Event(), threading.Event()
        gate: Chan[str] = Chan(1, process=False)

        async def handles_its_cancel() -> str:
            try:
                entered.set()
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                handling.set()
                return await gate.arecv()  # given no stop: the task's is set
            return "not cancelled"

        t = rt.spawn(handles_its_cancel)
        assert entered.wait(5.0)
        t.cancel()
        assert handling.wait(5.0)
        t.cancel()
        t.cancel()
        gate.send("handled")
        assert t.wait(timeout=5.0) == "handled"


class TestSpawn:
    def test_spawn_needs_a_running_runtime(self):
        runtime = Runtime(MagicMock(), local_config())
        with pytest.raises(RuntimeError, match="not running"):
            runtime.spawn(_waits_for_stop)
        runtime.start()
        runtime.cancel().join()
        with pytest.raises(RuntimeError, match="not running"):
            runtime.spawn(_waits_for_stop)

    def test_a_runtime_starts_once(self):
        """Single use: not started again while running nor after stop()."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        with pytest.raises(RuntimeError, match="started already"):
            rt.start()
        rt.cancel().join()
        with pytest.raises(RuntimeError, match="started already"):
            rt.start()

    def test_concurrent_spawns_get_distinct_ids_and_run_once_each(self, rt):
        """Spawns from many threads at once: one id per spawn, one call each."""
        calls: list[int] = []
        lock = threading.Lock()
        start = threading.Barrier(8)
        spawned: list[list[Task]] = [[] for _ in range(8)]

        def called(n: int) -> None:
            with lock:
                calls.append(n)

        def spawner(i: int) -> None:
            start.wait(5.0)
            for j in range(50):
                spawned[i].append(rt.spawn(called, i * 50 + j))

        threads = [threading.Thread(target=spawner, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        tasks = [t for chunk in spawned for t in chunk]
        for t in tasks:
            t.wait(timeout=5.0)
        assert len({t.id for t in tasks}) == 400
        assert sorted(calls) == list(range(400))

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_spawns_racing_stop_are_refused_or_ended(self, on_loop):
        """Every spawn either raises, or its task has ended once stop() returns:
        none slips past stop() and runs on."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        start = threading.Barrier(5)
        spawned: list[Task] = []
        lock = threading.Lock()

        def spawner() -> None:
            start.wait(5.0)
            for _ in range(100):
                try:
                    t = rt.spawn(_park if on_loop else _waits_for_stop)
                except RuntimeError:
                    return  # refused: the runtime is stopping
                with lock:
                    spawned.append(t)

        threads = [threading.Thread(target=spawner) for _ in range(4)]
        for thread in threads:
            thread.start()
        start.wait(5.0)
        rt.cancel(5.0).join()
        for thread in threads:
            thread.join(10.0)
        assert all(not t.alive() for t in spawned)


class TestSpawnHooks:
    """spawn(done=): for a layer that runs its own units as tasks, and
    learns of their ends."""

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_its_end_is_sent_with_what_it_returned(self, rt, on_loop):
        async def async_returns() -> int:
            return 42

        done = Chan[TaskDone](1)
        t = rt.spawn(async_returns if on_loop else (lambda: 42), done=done)
        assert done.recv(timeout=5.0) == TaskDone(t.id, None, 42, None)

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_its_end_is_sent_with_its_failure_which_is_not_logged(self, on_loop):
        lg, done = MagicMock(), Chan[TaskDone](1)
        with Runtime(lg, local_config()) as rt:
            rt.spawn(_async_boom if on_loop else _boom, done=done)
            assert isinstance(done.recv(timeout=5.0).error, ValueError)
        lg.warning.assert_not_called()

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_its_end_is_sent_with_its_stop_as_a_stopped_error(self, rt, on_loop):
        """As wait() raises it: a stop is an error, as Go's ctx.Err() is."""
        parked, entered = Parked(), threading.Event()

        def stops() -> None:
            entered.set()
            this_task().stop.wait()
            raise StoppedError("stopped")

        done = Chan[TaskDone](1)
        t = rt.spawn(parked.run if on_loop else stops, done=done)
        assert (parked.entered if on_loop else entered).wait(5.0)
        t.cancel()
        end = done.recv(timeout=5.0)
        assert (end.task_id, end.result) == (t.id, None)
        assert isinstance(end.error, StoppedError)

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_its_outcome_is_sent_and_waited_for_alike(self, on_loop):
        """done= adds where the end goes: a wait still gets the outcome, and a
        failure sent is not logged as well."""
        lg, done = MagicMock(), Chan[TaskDone](1)
        with Runtime(lg, local_config()) as rt:
            t = rt.spawn(_async_boom if on_loop else _boom, done=done)
            assert isinstance(done.recv(timeout=5.0).error, ValueError)
            with pytest.raises(ValueError):
                t.wait(5.0)
            returns = rt.spawn(abs, -3, done=done)
            assert returns.wait(5.0) == 3
            assert done.recv(timeout=5.0).result == 3
        lg.warning.assert_not_called()

    def test_detaching_it_once_its_end_is_sent_logs_nothing(self):
        lg, done = MagicMock(), Chan[TaskDone](1)
        with Runtime(lg, local_config()) as rt:
            t = rt.spawn(_boom, done=done)
            done.recv(timeout=5.0)
            t.detach()
            with pytest.raises(RuntimeError, match="detached"):
                t.wait()
        lg.warning.assert_not_called()

    def test_a_task_with_done_is_forgotten_as_it_ends(self, rt):
        fn, done = WaitsForStop(), Chan[TaskDone](1)
        t = rt.spawn(fn, done=done)
        assert fn.entered.wait(5.0)
        t.cancel()
        done.recv(timeout=5.0)
        assert not _tracked(rt, t)  # forgotten before its end is sent

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_tasks_ending_on_a_full_channel_do_not_wait_for_room(self, rt, on_loop):
        """Their ends wait on the loop instead, and none is lost."""

        async def async_returns(i: int) -> int:
            return i

        done = Chan[TaskDone](1)
        tasks = [
            rt.spawn(async_returns if on_loop else abs, i, done=done) for i in range(20)
        ]
        # All ended with nobody receiving, on room for one end
        assert _wait_until(lambda: not any(t.alive() for t in tasks))
        received = [done.recv(timeout=5.0) for _ in range(20)]
        assert {end.task_id for end in received} == {t.id for t in tasks}
        assert sorted(end.result for end in received) == list(range(20))

    def test_an_end_on_a_closed_channel_is_dropped(self, reported):
        lg, done = MagicMock(), Chan[TaskDone](1)
        done.close()
        with Runtime(lg, local_config()) as rt:
            t = rt.spawn(_boom, done=done)
            assert _wait_until(lambda: not t.alive())
        lg.warning.assert_not_called()
        assert not reported

    def test_an_end_waiting_for_room_is_dropped_as_the_channel_closes(self, rt):
        done = Chan[TaskDone](1)
        first, second = rt.spawn(abs, 1, done=done), rt.spawn(abs, 2, done=done)
        assert _wait_until(lambda: not first.alive() and not second.alive())
        assert _wait_until(
            lambda: len(rt._delivery._sending) == 1
        )  # Private: ends waiting
        done.close()
        assert _wait_until(lambda: not rt._delivery._sending)
        assert done.recv(timeout=5.0).task_id in (first.id, second.id)  # buffered
        with pytest.raises(ChanClosedError):
            done.recv(timeout=5.0)

    @pytest.mark.parametrize("full", [False, True], ids=["at-once", "once-room"])
    def test_an_end_carries_the_result_itself(self, rt, full):
        """In the Chan's own process nothing is pickled: the result arrives
        as the task returned it, one that could not cross included. A full
        Chan gets it from the loop, later. A Chan homed in another process
        gets a snapshot (test_process_chan.py)."""
        done: Chan[TaskDone] = Chan(1)
        if full:
            done.send(TaskDone(0, None, None, None))
            release = _hold_loop(rt)  # the later send runs from the loop
        result = threading.Lock()
        t = rt.spawn(lambda: result, done=done)  # a thread task: ends off the loop
        if full:
            assert _wait_until(lambda: not t._t.is_running())  # Private: ended
            release.set()
            assert done.recv(timeout=5.0).task_id == 0
        end = done.recv(timeout=5.0)  # the timeout is the failure path
        assert (end.task_id, end.error) == (t.id, None)
        assert end.result is result

    def test_an_end_waiting_for_room_is_refused_once_the_loop_is_stopping(
        self, monkeypatch
    ):
        """Scheduled past the host's gate, its send would start after the loop
        took the tasks to cancel, and outlive the loop. The loop is held, so
        its stop is under way when the lost task's call ends: its loss was
        scheduled before that, and this end's send never is."""
        ends: list[TaskDone] = []
        monkeypatch.setattr(Delivery, "_later", lambda *a: ends.append(a[-1]))
        rt, finish = (
            Runtime(MagicMock(), local_config(kill_timeout=0)),
            threading.Event(),
        )
        done = Chan[TaskDone](1)
        rt.start()
        done.send(TaskDone(0, None, None, None))  # full
        t = rt.spawn(finish.wait, 10.0, done=done)  # ends when told, not on stop
        release, loop_thread = _hold_loop(rt), rt._host._thread  # Private
        stopper = threading.Thread(target=lambda: rt.cancel(0).join())
        stopper.start()
        try:
            assert _wait_until(lambda: rt._host._closing)  # Private: its stop begun
            finish.set()
            assert _wait_until(lambda: not t._t.is_running())  # Private: its end sent
        finally:
            release.set()
            stopper.join(10.0)
        loop_thread.join(10.0)  # it has run all it was given
        assert not loop_thread.is_alive()
        assert [type(end.error) for end in ends] == [TaskLostError]

    def test_shutdown_waits_for_an_end_still_waiting_for_room(self):
        """A task its stop ended finds its channel full: the loop is kept,
        within the shutdown's timeout, until that end is sent."""
        rt, done, waits = (
            Runtime(MagicMock(), local_config()),
            Chan[TaskDone](1),
            WaitsForStop(),
        )
        rt.start()
        done.send(TaskDone(0, None, None, None))  # full
        t = rt.spawn(waits, done=done)
        assert waits.entered.wait(5.0)
        stopper = threading.Thread(target=lambda: rt.cancel(30.0).join())
        stopper.start()
        try:
            assert _wait_until(
                lambda: rt._delivery._sending
            )  # Private: it waits for room
            assert done.recv(timeout=5.0).task_id == 0
            assert done.recv(timeout=5.0).task_id == t.id
        finally:
            done.close()  # the failure path: no send is left waiting
            stopper.join(10.0)
        assert not stopper.is_alive()

    def test_shutdown_gives_up_on_an_end_nobody_makes_room_for(self):
        """At its timeout: the runtime is closed, and the end is dropped."""
        rt, done, waits = (
            Runtime(MagicMock(), local_config()),
            Chan[TaskDone](1),
            WaitsForStop(),
        )
        rt.start()
        done.send(TaskDone(0, None, None, None))  # full
        rt.spawn(waits, done=done)
        assert waits.entered.wait(5.0)
        rt.cancel(0).join()
        # Out of time, it does not wait for the loop, which drops the end
        if (loop_thread := rt._host._thread) is not None:  # Private
            loop_thread.join(5.0)
            assert not loop_thread.is_alive()
        assert done.recv(timeout=5.0).task_id == 0
        with pytest.raises(TimeoutError):
            done.recv(timeout=0)

    def test_the_ends_a_shutdown_gives_up_on_are_logged(self):
        rt, done = Runtime(lg := MagicMock(), local_config()), Chan[TaskDone](1)
        rt.start()
        for _ in range(3):
            assert rt.spawn(int, done=done).join(5.0)
        assert _wait_until(lambda: len(rt._delivery._sending) == 2)  # Private: for room
        rt.cancel(0).join()
        assert lg.warning.mock_calls == [
            call("task ends not delivered", extra={"count": 2})
        ]

    def test_a_shutdown_that_delivers_every_end_logs_nothing(self):
        done = Chan[TaskDone](1)
        with Runtime(lg := MagicMock(), local_config()) as rt:
            assert rt.spawn(int, done=done).join(5.0)
        assert lg.warning.mock_calls == []

    @pytest.mark.parametrize("lost", [False, True], ids=["ended", "lost"])
    def test_shutdown_waits_for_an_end_still_being_reported(self, monkeypatch, lost):
        """One whose end function runs: it is not on its way to the full
        channel yet, and its task is the runtime's no more."""
        rt, done = Runtime(lg := MagicMock(), local_config()), Chan[TaskDone](1)
        rt.start()
        done.send(TaskDone(0, None, None, None))  # full
        finish, reporting = threading.Event(), _HeldReport()
        t = rt.spawn(finish.wait, 10.0, done=done)
        t._on_end(reporting)
        threading.Thread(target=t.kill if lost else finish.set).start()
        assert reporting.entered.wait(5.0)
        reporting.release_as_waited_for(rt, monkeypatch)
        stopper = threading.Thread(target=lambda: rt.cancel(30.0).join())
        stopper.start()
        try:
            assert _wait_until(
                lambda: rt._delivery._sending
            )  # Private: it waits for room
            assert done.recv(timeout=5.0).task_id == 0
            assert done.recv(timeout=5.0).task_id == t.id
        finally:
            done.close()  # the failure path: no send is left waiting
            stopper.join(10.0)
            finish.set()  # not before: a lost task's second end could be counted
        assert not stopper.is_alive()
        assert call("task ends not delivered", extra=ANY) not in lg.warning.mock_calls

    def test_shutdown_waits_for_an_end_that_comes_as_it_waits(self):
        """A lost task's second one, behind the first in a full channel."""
        rt, done, fn = (
            Runtime(MagicMock(), local_config()),
            Chan[TaskDone](1),
            IgnoresItsStop(),
        )
        rt.start()
        done.send(TaskDone(0, None, None, None))  # full
        t = rt.spawn(fn, done=done)
        assert fn.entered.wait(5.0)
        t.kill()
        assert _wait_until(lambda: len(rt._delivery._sending) == 1)  # Private: for room
        stopper = threading.Thread(target=lambda: rt.cancel(30.0).join())
        stopper.start()
        try:
            assert _wait_until(lambda: rt._closing)  # Private: it waits
            fn.release.set()
            assert _wait_until(lambda: len(rt._delivery._sending) == 2)
            assert done.recv(timeout=5.0).task_id == 0
            assert _wait_until(
                lambda: len(rt._delivery._sending) == 1
            )  # the first is sent
            assert isinstance(done.recv(timeout=5.0).error, TaskLostError)
            assert done.recv(timeout=5.0).overdue is not None
        finally:
            fn.release.set()
            done.close()  # the failure path: no send is left waiting
            stopper.join(10.0)
        assert not stopper.is_alive()

    @pytest.mark.parametrize("full", [False, True], ids=["room", "full"])
    def test_an_end_reported_after_the_shutdown_is_logged_if_dropped(self, full):
        """Sent at once if its channel has room; the loop that would wait for
        room is closed."""
        rt, done = Runtime(lg := MagicMock(), local_config()), Chan[TaskDone](1)
        rt.start()
        if full:
            done.send(TaskDone(0, None, None, None))
        finish, reporting = threading.Event(), _HeldReport()
        t = rt.spawn(finish.wait, 10.0, name="slow", done=done)
        t._on_end(reporting)
        finish.set()
        assert reporting.entered.wait(5.0)
        try:
            rt.cancel(0).join()
            assert lg.warning.mock_calls == []
        finally:
            reporting.release.set()
        assert t._t.join(5.0)  # Private: its thread, until it has reported
        assert lg.warning.mock_calls == ([_dropped(t)] if full else [])
        assert done.recv(timeout=0).task_id == (0 if full else t.id)

    @pytest.mark.parametrize("full", [False, True], ids=["room", "full"])
    def test_an_end_function_can_shut_down(self, full):
        """It does not wait for the end it is itself called for, which is
        reported after."""
        rt, done = Runtime(lg := MagicMock(), local_config()), Chan[TaskDone](1)
        rt.start()
        if full:
            done.send(TaskDone(0, None, None, None))
        release, shut = threading.Event(), threading.Event()
        t = rt.spawn(release.wait, 10.0, name="last", done=done)

        def shut_down(_: TaskDone) -> None:
            rt.cancel(30.0).join()
            shut.set()

        t._on_end(shut_down)
        release.set()
        assert shut.wait(5.0)
        assert t._t.join(5.0)  # Private: its thread, until it has reported
        assert lg.warning.mock_calls == ([_dropped(t)] if full else [])
        assert done.recv(timeout=0).task_id == (0 if full else t.id)

    def test_stop_sends_the_end_of_each_task_it_ends(self):
        parked, waits = Parked(), WaitsForStop()
        done = Chan[TaskDone](2)
        with Runtime(MagicMock(), local_config()) as rt:
            on_loop = rt.spawn(parked.run, done=done)
            on_thread = rt.spawn(waits, done=done)
            assert parked.entered.wait(5.0)
            assert waits.entered.wait(5.0)
        received = {end.task_id: end for end in (done.recv(0), done.recv(0))}
        assert isinstance(received[on_loop.id].error, StoppedError)
        assert received[on_thread.id].result.is_set()
        with pytest.raises(TimeoutError):  # one end each
            done.recv(0)

    def test_a_refused_spawn_sends_no_end(self):
        done = Chan[TaskDone](1)
        with pytest.raises(RuntimeError, match="not running"):
            Runtime(MagicMock(), local_config()).spawn(lambda: None, done=done)
        with pytest.raises(TimeoutError):
            done.recv(0)


class TestAwait:
    """``await task``: wait() for a coroutine, on the runtime's loop or another."""

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_loop_task_awaits_a_task(self, rt, on_loop):
        async def async_returns(n: int) -> int:
            return abs(n)

        async def parent() -> int:
            return await rt.spawn(async_returns if on_loop else abs, -42)

        assert rt.spawn(parent).wait(timeout=5.0) == 42

    @pytest.mark.asyncio
    async def test_a_coroutine_on_another_loop_awaits_a_task(self, rt):
        t = rt.spawn(abs, -42)
        assert await asyncio.wait_for(t, 5.0) == 42
        assert await t == 42  # as often as wanted

    @pytest.mark.asyncio
    async def test_it_raises_what_the_task_raised(self, rt):
        with pytest.raises(ValueError, match="boom"):
            await asyncio.wait_for(rt.spawn(_boom), 5.0)

    @pytest.mark.asyncio
    async def test_it_raises_stopped_error_for_a_stopped_task(self, rt):
        parked = Parked()
        t = rt.spawn(parked.run)
        assert parked.entered.wait(5.0)
        t.cancel()
        with pytest.raises(StoppedError):
            await asyncio.wait_for(t, 5.0)

    @pytest.mark.asyncio
    async def test_a_cancelled_await_leaves_the_task_and_no_wake(self, rt):
        """A timeout on the await, from asyncio.wait_for() or asyncio.timeout(),
        is such a cancel."""
        fn = WaitsForStop()
        t = rt.spawn(fn)
        # Entered: a cancel before would skip the call, and wait() would
        # raise StoppedError rather than return the stop
        assert fn.entered.wait(5.0)
        awaiting = asyncio.ensure_future(t)
        for _ in range(3):
            await asyncio.sleep(0)  # the await is waiting by now
        assert t._t.wakes  # Private: the wakes of the awaits waiting
        awaiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await awaiting
        assert not t._t.wakes
        assert (await t.cancel()).is_set()

    @pytest.mark.asyncio
    async def test_two_awaits_both_get_the_result(self, rt):
        release = threading.Event()
        t = rt.spawn(release.wait, 5.0)

        async def awaits() -> bool:
            return await t

        # Two coroutines: gather() awaits a repeated argument only once
        both = asyncio.gather(awaits(), awaits())
        await asyncio.sleep(0)  # both are waiting by now
        assert len(t._t.wakes or ()) == 2  # Private: one wake per await
        release.set()
        assert await asyncio.wait_for(both, 5.0) == [True, True]

    @pytest.mark.asyncio
    async def test_awaiting_a_detached_task_is_refused(self, rt):
        t = rt.spawn(_waits_for_stop)
        t.detach()
        with pytest.raises(RuntimeError, match="detached"):
            await t
        t.cancel()

    @pytest.mark.parametrize("on_loop", [True, False], ids=["loop", "thread"])
    def test_a_task_awaiting_itself_is_refused(self, rt, on_loop):
        """It would wait for its own end forever; a thread task awaits on a
        loop of its own."""
        me: list[Task] = []
        spawned = threading.Event()

        async def awaits_itself() -> None:
            assert spawned.wait(5.0)
            await asyncio.wait_for(me[0], 5.0)  # the timeout is the failure path

        def runs_a_loop() -> None:
            asyncio.run(awaits_itself())

        me.append(rt.spawn(awaits_itself if on_loop else runs_a_loop))
        spawned.set()
        with pytest.raises(RuntimeError, match="itself"):
            me[0].wait(timeout=10.0)


class TestJoin:
    """join() and ajoin(): a wait for a task's end, refused where wait() and
    ``await task`` are. Their results are the Task contract's."""

    def test_join_on_the_loop_is_refused(self, rt):
        """Joining on the loop thread would block every task on it."""
        target = rt.spawn(Parked().run)

        async def joins() -> None:
            target.join(2.0)

        with pytest.raises(RuntimeError, match="block"):
            rt.spawn(joins).wait(timeout=5.0)

    def test_an_ended_task_is_joined_on_the_loop(self, rt):
        """Nothing is waited for: the loop is not blocked."""
        ended = rt.spawn(abs, -42)
        assert ended.wait(timeout=5.0) == 42

        async def joins() -> bool:
            return ended.join(0)

        assert rt.spawn(joins).wait(timeout=5.0) is True

    def test_a_running_task_is_polled_on_the_loop(self, rt):
        """A timeout of 0 waits for nothing, so the loop is not blocked:
        join() answers that the task still runs, and wait() that its time
        is up."""
        fn = WaitsForStop()
        target = rt.spawn(fn)
        assert fn.entered.wait(5.0)

        async def polls() -> bool:
            with pytest.raises(TimeoutError, match="still running"):
                target.wait(0)
            return target.join(0)

        assert rt.spawn(polls).wait(timeout=5.0) is False
        assert target.cancel().join(5.0)

    def test_a_task_joining_itself_is_refused(self, rt):
        me: list[Task] = []
        spawned = threading.Event()

        def joins_itself() -> None:
            assert spawned.wait(5.0)
            me[0].join(1.0)

        me.append(rt.spawn(joins_itself))
        spawned.set()
        with pytest.raises(RuntimeError, match="itself"):
            me[0].wait(timeout=5.0)

    def test_a_task_awaiting_its_own_end_is_refused(self, rt):
        me: list[Task] = []
        spawned = threading.Event()

        async def joins_itself() -> None:
            assert spawned.wait(5.0)
            await me[0].ajoin(5.0)  # the timeout is the failure path

        me.append(rt.spawn(joins_itself))
        spawned.set()
        with pytest.raises(RuntimeError, match="itself"):
            me[0].wait(timeout=10.0)

    @pytest.mark.asyncio
    async def test_a_coroutine_on_another_loop_joins_a_task(self, rt):
        fn = WaitsForStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        assert await t.ajoin(0) is False
        assert await t.cancel().ajoin(5.0) is True
        assert await t.ajoin() is True  # as often as wanted

    @pytest.mark.asyncio
    async def test_an_ajoin_whose_time_is_up_leaves_the_task_and_no_wake(
        self, rt, monkeypatch: pytest.MonkeyPatch
    ):
        advance = hold_clock(monkeypatch)
        fn = WaitsForStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        joining = asyncio.ensure_future(t.ajoin(1.0))
        for _ in range(3):
            await asyncio.sleep(0)  # the join is waiting by now
        assert t._t.wakes  # Private: the wakes of the waits still waiting
        advance(1.0)
        assert await settled(joining) is False
        assert not t._t.wakes
        assert (await t.cancel()).is_set()

    @pytest.mark.asyncio
    async def test_an_end_as_the_ajoin_time_runs_out_answers_true(
        self, rt, monkeypatch: pytest.MonkeyPatch
    ):
        """The task's end and the join's timer come due in one pass of the
        loop, the end first: its wake is queued for the next pass, so the
        timer ends the wait, which still answers for the task as it stands."""
        advance = hold_clock(monkeypatch)
        settles = record_settles(monkeypatch)
        fn = WaitsForStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        ended: list[bool] = []

        def ends() -> None:
            # Private: the task's thread is joined, not the task. The thread
            # exits once the join's wake is queued; Task.join() answers as
            # soon as the task is marked ended, which comes before that
            ended.append(t.cancel()._t.join(5.0))

        # Due before the join's timer, and in the same pass: one advance
        # passes both deadlines
        asyncio.get_running_loop().call_later(0.5, ends)
        joining = asyncio.ensure_future(t.ajoin(1.0))
        for _ in range(3):
            await asyncio.sleep(0)  # the join is waiting by now
        assert t._t.wakes  # Private: the wakes of the waits still waiting
        advance(1.0)
        assert await settled(joining) is True
        assert ended == [True]
        assert settles == [False, True]  # the timer first, the end's wake after

    @pytest.mark.asyncio
    async def test_a_cancelled_ajoin_leaves_the_task_and_no_wake(self, rt):
        fn = WaitsForStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        joining = asyncio.ensure_future(t.ajoin())
        for _ in range(3):
            await asyncio.sleep(0)  # the join is waiting by now
        assert t._t.wakes  # Private: the wakes of the waits still waiting
        joining.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joining
        assert not t._t.wakes
        assert (await t.cancel()).is_set()


def _returns_on_its_stop(entered: threading.Event) -> str:
    entered.set()
    this_task().stop.wait()
    return "finished"


class Swallows:
    """An async function that swallows every interruption until released."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = False

    async def run(self) -> None:
        self.entered.set()
        while not self.release:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.Event().wait()


def _ignores_its_stop_until(entered: threading.Event, release: threading.Event) -> None:
    entered.set()
    release.wait(30.0)


async def _swallows_until(entered: threading.Event, release: threading.Event) -> None:
    """Swallows every interruption, its kill's too, until *release* is set."""
    entered.set()
    while not release.is_set():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.to_thread(release.wait, 30.0)


@uninterrupted
async def _aignores_its_stop(entered: threading.Event) -> None:
    entered.set()
    await asyncio.Event().wait()


@contextlib.contextmanager
def sigint_handled_by(handler: Any) -> Iterator[None]:
    """SIGINT handled by *handler* meanwhile: a test's background job starts
    with it ignored, a terminal's with Python's default."""
    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


PROMPT = "interrupted: stopping in order; interrupt again to kill"


class TestInterrupted:
    """Ctrl-C as a stop is set, on the main thread: the rest of the stop is
    carried out all the same, and the interrupt raised after it."""

    def test_no_prompt_to_interrupt_again_where_the_program_handles_sigint(
        self,
    ) -> None:
        """As under the App framework, whose handler ignores a second signal:
        a second Ctrl-C would not reach the runtime."""
        lg = MagicMock()
        with (
            sigint_handled_by(lambda *_: None),
            pytest.raises(KeyboardInterrupt),
            Runtime(lg, local_config()),
        ):
            raise KeyboardInterrupt
        assert call(PROMPT) not in lg.info.call_args_list

    @pytest.fixture
    def interrupt(self, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
        """Has the test's next set() of a stop raise KeyboardInterrupt, once it is set."""
        real_set, here = StopSignal.set, threading.get_ident()

        def interrupted(stop: StopSignal) -> None:
            if threading.get_ident() != here:  # the loop's, as the task ends
                return real_set(stop)
            monkeypatch.setattr(StopSignal, "set", real_set)  # this call only
            real_set(stop)
            raise KeyboardInterrupt

        return lambda: monkeypatch.setattr(StopSignal, "set", interrupted)

    def test_a_kill_still_hard_stops_the_task(
        self, rt: Runtime, interrupt: Callable[[], None]
    ) -> None:
        entered = threading.Event()
        t = rt.spawn(_aignores_its_stop, entered)
        assert entered.wait(5.0)
        interrupt()
        with pytest.raises(KeyboardInterrupt):
            t.kill()
        assert t.join(5.0)
        with pytest.raises(StoppedError):
            t.wait(0)

    def test_the_runtimes_cancel_still_stops_every_task(
        self, rt: Runtime, interrupt: Callable[[], None]
    ) -> None:
        waits = WaitsForStop()
        t = rt.spawn(waits)
        assert waits.entered.wait(5.0)
        interrupt()
        with pytest.raises(KeyboardInterrupt):
            rt.cancel(5.0)
        assert t.join(5.0)
        assert t.wait(0).is_set()

    def test_leaving_a_with_block_closes_the_runtime_its_cancel_interrupted(
        self, interrupt: Callable[[], None]
    ) -> None:
        """The join still runs: its tasks ended, the runtime closed, then the
        interrupt goes on."""
        waits = WaitsForStop()
        with (
            pytest.raises(KeyboardInterrupt),
            Runtime(MagicMock(), local_config()) as rt,
        ):
            t = rt.spawn(waits)
            assert waits.entered.wait(5.0)
            interrupt()
        assert not t.alive()
        assert rt._closed.is_set()  # Private
        assert not rt._io._thread.is_alive()  # Private

    def test_an_interrupt_in_the_joins_wait_closes_the_runtime(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As Ctrl-C while a task has its deadline still ahead. A later join
        waits for the task still running, rather than returning at once."""
        fn = IgnoresItsStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        try:
            rt.cancel(math.inf)
            interrupted = MagicMock(side_effect=KeyboardInterrupt)
            monkeypatch.setattr(rt, "_ends_within", interrupted)  # Private
            with pytest.raises(KeyboardInterrupt):
                rt.join()
            assert rt._closed.is_set()  # Private
            assert not rt._io._thread.is_alive()  # Private
            monkeypatch.undo()
            assert not rt.join(0)  # its task still runs
        finally:
            fn.release.set()
        assert rt.join(5.0)
        assert not t.alive()

    def test_an_interrupt_in_a_with_blocks_stop_kills_what_still_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As a second Ctrl-C while leaving the with block: the task deaf to
        its stop is killed, not waited for, the runtime closed, and the
        interrupt goes on."""
        lg, fn = MagicMock(), IgnoresItsStop()
        try:
            with (
                sigint_handled_by(signal.default_int_handler),
                pytest.raises(KeyboardInterrupt),
                Runtime(lg, local_config()) as rt,
            ):
                t = rt.spawn(fn, name="deaf")
                assert fn.entered.wait(5.0)
                ends_within = rt._ends_within  # Private

                def interrupted_once(*args: Any) -> bool:
                    monkeypatch.setattr(rt, "_ends_within", ends_within)
                    raise KeyboardInterrupt

                monkeypatch.setattr(rt, "_ends_within", interrupted_once)
                raise KeyboardInterrupt  # the first
            with pytest.raises(TaskLostError):  # killed, not left running
                t.wait(0)
            assert rt._closed.is_set()  # Private
            lg.info.assert_any_call(PROMPT)
            lg.warning.assert_any_call(
                "interrupted while stopping: killing the tasks still running",
                extra={"tasks": ["deaf"]},
            )
        finally:
            fn.release.set()

    def test_an_interrupt_right_after_the_prompt_to_interrupt_again_kills(
        self,
    ) -> None:
        """As a second Ctrl-C the moment the log asks for it, before the stop
        began: the task deaf to its stop is killed, the runtime closed."""
        lg, fn = MagicMock(), IgnoresItsStop()
        prompts = iter([KeyboardInterrupt])

        def info(msg: str, **kwargs: Any) -> None:
            if "interrupt again" in msg and (error := next(prompts, None)):
                raise error

        lg.info.side_effect = info
        try:
            with (
                sigint_handled_by(signal.default_int_handler),
                pytest.raises(KeyboardInterrupt),
                Runtime(lg, local_config()) as rt,
            ):
                t = rt.spawn(fn, name="deaf")
                assert fn.entered.wait(5.0)
                raise KeyboardInterrupt  # the first
            assert rt._closed.is_set()  # Private
            with pytest.raises(TaskLostError):  # killed, not left running
                t.wait(0)
        finally:
            fn.release.set()
            if not rt._closed.is_set():  # Private
                rt.cancel().join(10.0)

    def test_a_cancel_in_an_async_with_blocks_stop_kills_what_still_runs(
        self,
    ) -> None:
        """As a second Ctrl-C under asyncio.run, which cancels the task that
        awaits the stop: the task deaf to its stop is killed, not waited for
        to its deadline."""
        fn, ran = IgnoresItsStop(), threading.Event()
        held: dict[str, Any] = {}

        async def body() -> None:
            async with Runtime(MagicMock(), local_config(stop_timeout=60.0)) as rt:
                held["rt"], held["t"] = rt, rt.spawn(fn, name="deaf")
                ran.set()
                await asyncio.to_thread(fn.entered.wait, 5.0)
                raise asyncio.CancelledError  # the first, as asyncio.run's

        async def scenario() -> None:
            task = asyncio.create_task(body())
            assert await asyncio.to_thread(ran.wait, 5.0)
            assert await asyncio.to_thread(held["rt"]._end_asked.wait, 5.0)  # Private
            task.cancel()  # the second
            with pytest.raises(asyncio.CancelledError):
                await task

        try:
            asyncio.run(scenario())
            with pytest.raises(TaskLostError):  # killed, not left to its deadline
                held["t"].wait(0)
        finally:
            fn.release.set()

    @pytest.mark.parametrize("exit_kind", ["sync", "async"])
    def test_an_end_whose_cancel_was_interrupted_before_it_began_closes(
        self, exit_kind: str, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As Ctrl-C before the cancel asked for the end: the join still has
        one to wait for, in the with exit and in the async with exit."""
        cancel = rt.cancel
        calls = iter([KeyboardInterrupt, None])

        def interrupted_first(timeout: float | TimeoutPolicy | None = None) -> Runtime:
            if (error := next(calls, None)) is not None:
                raise error
            return cancel(timeout)

        monkeypatch.setattr(rt, "cancel", interrupted_first)
        raised: list[BaseException] = []

        def end() -> None:
            try:
                if exit_kind == "sync":
                    rt._end()  # Private
                else:
                    asyncio.run(rt._aend())  # Private
            except BaseException as e:
                raised.append(e)

        ender = threading.Thread(target=end)
        ender.start()
        try:
            ender.join(5.0)
            assert not ender.is_alive()
        finally:
            cancel()  # if the end still waits
            ender.join(5.0)
        assert [type(e) for e in raised] == [KeyboardInterrupt]
        assert rt._closed.is_set()  # Private

    @pytest.mark.parametrize("exit_kind", ["sync", "async"])
    def test_an_interrupt_in_the_stops_cancel_kills_what_still_runs(
        self, exit_kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As a second Ctrl-C while the stop's cancel runs, before its join:
        the task deaf to its stop is killed, not waited for to its deadline."""
        lg, fn = MagicMock(), IgnoresItsStop()
        rt = Runtime(lg, local_config(stop_timeout=60.0))
        rt.start()
        cancel = rt.cancel

        def interrupted(timeout: float | TimeoutPolicy | None = None) -> Runtime:
            monkeypatch.setattr(rt, "cancel", cancel)
            cancel(timeout)
            raise KeyboardInterrupt

        raised: list[BaseException] = []

        def end() -> None:
            try:
                if exit_kind == "sync":
                    rt._end()  # Private
                else:
                    asyncio.run(rt._aend())  # Private
            except BaseException as e:
                raised.append(e)

        ender = threading.Thread(target=end)
        try:
            t = rt.spawn(fn, name="deaf")
            assert fn.entered.wait(5.0)
            monkeypatch.setattr(rt, "cancel", interrupted)
            ender.start()
            ender.join(5.0)
            assert not ender.is_alive()  # not waiting for the deadline
            assert [type(e) for e in raised] == [KeyboardInterrupt]
            with pytest.raises(TaskLostError):
                t.wait(0)
            lg.warning.assert_any_call(
                "interrupted while stopping: killing the tasks still running",
                extra={"tasks": ["deaf"]},
            )
        finally:
            fn.release.set()
            if ender.is_alive():
                ender.join(5.0)

    def test_the_runtimes_cancel_still_wakes_a_task_not_cancelled(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t = rt.spawn(_waits_for_stop)
        waited = t._t.stop._waited()  # Private: what the task waits on
        assert _wait_until(lambda: bool(waited._waiters))
        cancel = MagicMock(side_effect=KeyboardInterrupt)
        monkeypatch.setattr(type(t._t), "cancel", cancel)
        with pytest.raises(KeyboardInterrupt):
            rt.cancel(5.0)
        assert t.join(5.0)
        assert not t.lost


class TestPastACancel:
    """A task still running at its cancel's deadline is hard-stopped, and one
    the hard stop does not end is lost."""

    def test_a_task_still_running_is_hard_stopped(self, rt: Runtime) -> None:
        entered = threading.Event()
        t = rt.spawn(_aignores_its_stop, entered, name="busy")
        assert entered.wait(5.0)
        assert t.cancel(0).join(5.0)
        with pytest.raises(StoppedError):
            t.wait(0)

    def test_a_thread_that_ended_is_not_lost(self, rt: Runtime) -> None:
        """It ended as it was given up on: it is not flagged, and nothing is logged."""
        t = rt.spawn(lambda: None)  # a plain function: on a thread
        assert t.join(5.0)
        rt._tree.lose(t._t)  # Private: the runtime's lose step
        assert not t.lost
        rt.lg.warning.assert_not_called()

    def test_a_thread_still_running_is_lost(self, rt: Runtime) -> None:
        """Nothing ends a thread: it is left running, has ended for the runtime,
        and is logged as it overran and as it is lost, once: a second cancel
        finds none."""
        fn = IgnoresItsStop()
        t = rt.spawn(fn, name="deaf")
        assert fn.entered.wait(5.0)
        named = {"task_id": t.id, "task_name": "deaf"}
        try:
            assert t.cancel(0).join(5.0)
            assert t.lost and not t.alive()
            assert rt.lg.warning.mock_calls == [
                call("task overran its cancel", extra=named | {"timeout": 0}),
                call("task lost", extra=named),
            ]
            t.cancel(0)
            assert len(rt.lg.warning.mock_calls) == 2
        finally:
            fn.release.set()

    def test_a_thread_killed_is_lost_once(self, rt: Runtime) -> None:
        """kill() gives up on it at once: logged once, and a later kill finds
        it gone."""
        fn = IgnoresItsStop()
        t = rt.spawn(fn, name="deaf")
        assert fn.entered.wait(5.0)
        try:
            t.cancel().kill()
            assert t.lost and not t.alive()
            rt.lg.warning.assert_called_once_with(
                "task lost", extra={"task_id": t.id, "task_name": "deaf"}
            )
            t.kill()
            rt.lg.warning.assert_called_once()
        finally:
            fn.release.set()

    def test_one_cancel_gives_every_task_the_same_deadline(self, rt: Runtime) -> None:
        """Not its timeout each after the one before: the runtime's join()
        waits at most the timeout for all."""
        fns = [IgnoresItsStop() for _ in range(3)]
        hung = [rt.spawn(fn) for fn in fns]
        assert all(fn.entered.wait(5.0) for fn in fns)
        try:
            rt.cancel(math.inf)
            assert len({t._t.deadline for t in hung}) == 1  # Private
        finally:
            for fn in fns:
                fn.release.set()


# A runtime whose cancel(), given no timeout, hard-stops at once
_SHORT_STOP = local_config(stop_timeout=0.01, kill_timeout=0)


class TestCancelAndJoin:
    """cancel() tells every task to stop, and join() waits for them and closes
    the runtime."""

    def test_it_tells_every_task_and_waits_for_them(self, rt: Runtime) -> None:
        entered = threading.Event()
        t = rt.spawn(_returns_on_its_stop, entered)
        assert entered.wait(5.0)  # stopped before its call, the call is skipped
        rt.cancel(30.0).join()
        assert t.wait(0) == "finished"
        rt.lg.warning.assert_not_called()
        with pytest.raises(RuntimeError, match="runtime is not running"):
            rt.spawn(_returns_on_its_stop, entered)

    def test_a_task_that_ignores_its_stop_is_hard_stopped(self, rt: Runtime) -> None:
        entered = threading.Event()
        t = rt.spawn(_aignores_its_stop, entered, name="busy")
        assert entered.wait(5.0)
        rt.cancel(0).join()
        with pytest.raises(StoppedError):
            t.wait(0)

    def test_a_join_closes_with_the_runtime_on_a_clock_ahead_of_the_real_one(
        self, rt: Runtime
    ) -> None:
        """As on a machine just booted, its real clock behind the fake one
        the runtime is on: the shutdown log times each stage on one clock."""
        ahead = time.monotonic() + 1000.0
        with FakeClock(start=ahead, modules=STOP_CLOCKS[:2]):
            assert rt.cancel().join(5.0)

    def test_the_ends_get_a_stage_of_their_own_after_the_tasks(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch, fake_clock: FakeClock
    ) -> None:
        """The ends still on their way get STAGE_TIMEOUT from the tasks' end,
        though the tasks overran the cancel's timeout, and that of the stage
        before, which took none: there is no spawner to stop."""
        fake_clock.patch(*STOP_CLOCKS[:2])
        left: dict[str, float] = {}

        def tasks_ended(end_by: float) -> bool:
            fake_clock.sleep(0.2)  # past the whole timeout
            return True

        def drain(deadline: float) -> None:
            left["ends"] = deadline - fake_clock.monotonic()

        monkeypatch.setattr(rt, "_tasks_ended", tasks_ended)  # Private
        monkeypatch.setattr(rt._delivery, "drain", drain)  # Private
        rt.cancel(0.1).join()
        assert left == {"ends": pytest.approx(2 * STAGE_TIMEOUT)}

    def test_the_loop_and_rt_io_have_ended_once_it_returns(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A task outlives the timeout and is lost: the runtime's own stages
        are still each waited for, in order."""
        # Ample, so a loaded machine's slow join is not taken for an overrun
        monkeypatch.setattr("appinfra.runtime.core.base.STAGE_TIMEOUT", 5.0)
        release, entered = threading.Event(), threading.Event()
        rt.spawn(_aignores_its_stop, entered)  # the loop runs
        assert entered.wait(5.0)
        rt.spawn(release.wait, 30.0)  # a thread that ignores its stop
        try:
            rt.cancel(0).join()
            assert rt._host._thread is None  # Private: joined
            assert not rt._io._thread.is_alive()  # Private
        finally:
            release.set()

    def test_a_second_join_returns_at_once(self, rt: Runtime) -> None:
        assert rt.cancel(0).join()
        assert rt.join(0)

    def test_leaving_the_with_block_cancels_and_joins(self) -> None:
        """And loses a task that did not stop, as cancel() past its timeout does."""
        swallows = Swallows()
        with Runtime(MagicMock(), _SHORT_STOP) as rt:
            t = rt.spawn(swallows.run)
            assert swallows.entered.wait(5.0)
        assert t.lost

    def test_an_error_leaving_the_with_block_goes_through(self) -> None:
        """The block's own error is the one raised: a task that did not stop
        is lost all the same, and the loop it keeps running is not waited
        for past its stage."""
        swallows = Swallows()
        lg = MagicMock()
        try:
            with (
                pytest.raises(ValueError, match="the block's"),
                Runtime(lg, _SHORT_STOP) as rt,
            ):
                t = rt.spawn(swallows.run, name="deaf")
                assert swallows.entered.wait(5.0)
                raise ValueError("the block's")
            named = {"task_id": t.id, "task_name": "deaf"}
            assert lg.warning.mock_calls == [
                call("task overran its cancel", extra=named | {"timeout": 0.01}),
                call("task lost", extra=named),
                call(
                    "shutdown stage not ended in time",
                    extra={"stage": "loop", "after": ANY, "timeout": ANY},
                ),
            ]
        finally:
            swallows.release = True  # the loop's thread may end now


class TestTheRuntimesShutdown:
    """Runtime on the Shutdown protocol: cancel(), kill(), join()."""

    def test_its_tasks_get_the_cancels_policy_itself(self, rt: Runtime) -> None:
        """The runtime is no level: a task spawned on it is its top."""
        t = rt.spawn(_waits_for_stop)
        assert rt.cancel(ReducedTimeout(30.0)).join(5.0)
        kill = rt._config.kill_timeout  # Private
        assert seconds(t._t.cancelled) == (30.0, kill)  # Private

    def test_a_join_given_no_cancel_waits_for_one(self, rt: Runtime) -> None:
        rt.spawn(_waits_for_stop)
        assert rt.join(0) is False
        joined: list[bool] = []
        joiner = threading.Thread(target=lambda: joined.append(rt.join(5.0)))
        joiner.start()
        rt.cancel()
        joiner.join(5.0)
        assert joined == [True]

    def test_a_kill_returns_at_once_and_a_join_ends_it(self, rt: Runtime) -> None:
        fn = IgnoresItsStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        try:
            assert rt.kill() is rt
            assert t.lost  # a thread, lost at once
            with pytest.raises(RuntimeError, match="runtime is not running"):
                rt.spawn(_waits_for_stop)
            assert rt.join(5.0)
        finally:
            fn.release.set()

    def test_a_cancel_is_final(self, rt: Runtime) -> None:
        assert rt.cancel() is rt
        with pytest.raises(RuntimeError, match="runtime is not running"):
            rt.spawn(_waits_for_stop)

    def test_joins_at_once_close_it_once(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        closes = MagicMock(wraps=rt._close_after_tasks)  # Private
        monkeypatch.setattr(rt, "_close_after_tasks", closes)
        rt.cancel()
        joined: list[bool] = []
        joiners = [
            threading.Thread(target=lambda: joined.append(rt.join(5.0)))
            for _ in range(3)
        ]
        for joiner in joiners:
            joiner.start()
        for joiner in joiners:
            joiner.join(5.0)
        assert joined == [True] * 3
        closes.assert_called_once()

    def test_a_join_returns_false_while_a_task_runs(self, rt: Runtime) -> None:
        fn = IgnoresItsStop()
        rt.spawn(fn)
        assert fn.entered.wait(5.0)
        try:
            assert rt.cancel(math.inf).join(0) is False  # a cancel that kills nothing
        finally:
            fn.release.set()
        assert rt.join(5.0)

    def test_a_join_loses_a_task_no_timer_killed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As once rt-io has died: past its deadline and kill_timeout, the
        join's own wait kills the task and loses it."""
        rt = Runtime(MagicMock(), local_config(kill_timeout=0))
        rt.start()
        fn = IgnoresItsStop()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(rt._tree, "_arm", lambda at: None)  # Private: no timer
                patch.setattr("appinfra.runtime.core.base.STAGE_TIMEOUT", 0.0)
                rt.cancel(0)
                assert rt._ended_by(t._t, math.inf)  # Private: join()'s wait
            assert t.lost
            assert rt.join(5.0)
        finally:
            fn.release.set()

    @pytest.mark.parametrize("end", ["cancel-no-kill", "kill"])
    def test_a_join_without_timeout_waits_for_a_task_with_no_deadline(
        self, end: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """cancel(math.inf) and kill() give no deadline: the join waits for
        the task's end, unbounded, rather than failing."""
        # kill_timeout past the test: no timer loses the killed task meanwhile
        rt = Runtime(MagicMock(), local_config(kill_timeout=60.0))
        rt.start()
        entered, release, waiting = (threading.Event() for _ in range(3))
        ends_within = rt._ends_within  # Private: join()'s wait for a task
        joined: list[object] = []

        def waits(t: _Task, timeout: float | None) -> bool:
            waiting.set()
            return ends_within(t, timeout)

        def join() -> None:
            try:
                joined.append(rt.join())
            except Exception as e:
                joined.append(e)

        try:
            if end == "kill":
                rt.spawn(_swallows_until, entered, release)
            else:
                rt.spawn(_ignores_its_stop_until, entered, release)
            assert entered.wait(5.0)
            monkeypatch.setattr(rt, "_ends_within", waits)
            rt.kill() if end == "kill" else rt.cancel(math.inf)
            joiner = threading.Thread(target=join)
            joiner.start()
            assert waiting.wait(5.0)
            release.set()  # once the join waits for the task's end
            joiner.join(5.0)
            assert not joiner.is_alive()
            assert joined == [True]
            assert rt._closed.is_set()  # Private: the join closed it
        finally:
            release.set()
            rt.kill().join(5.0)  # on a failure; at once once joined

    def test_a_join_loses_a_killed_task_once_its_lose_timer_is_gone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As on rt-io's death after the kill: the join's backstop is the
        kill's kill_timeout on, the task deaf to its kill lost there."""
        rt = Runtime(MagicMock(), local_config(kill_timeout=0.1))
        rt.start()
        entered, release = threading.Event(), threading.Event()
        try:
            t = rt.spawn(_swallows_until, entered, release)
            assert entered.wait(5.0)
            # Private: the kill's lose, on rt-io, never comes
            monkeypatch.setattr(rt._tree, "_unless_ended", MagicMock())
            assert rt.kill().join(5.0)
            assert t.lost
        finally:
            release.set()
            rt.kill().join(5.0)  # on a failure; at once once joined

    @pytest.mark.parametrize("end", ["cancel", "kill"])
    def test_a_join_wakes_only_once_the_end_has_reached_every_task(
        self, end: str, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A join waiting as the end comes finds no task the end has yet to
        reach: each is marked at its own level first, or killed."""
        rt.spawn(_waits_for_stop)
        woken: list[bool] = []  # Private below: whether a join could run yet
        if end == "cancel":
            cancel_tree = rt._cancel_tree

            def marks(policy: TimeoutPolicy) -> None:
                woken.append(rt._end_asked.is_set())
                cancel_tree(policy)

            monkeypatch.setattr(rt, "_cancel_tree", marks)
            rt.cancel()
        else:
            kill = rt._tree._kill

            def kills(t: _Task) -> None:
                woken.append(rt._end_asked.is_set())
                kill(t)

            monkeypatch.setattr(rt._tree, "_kill", kills)
            rt.kill()
        assert woken == [False]
        assert rt._end_asked.is_set()
        assert rt.join(5.0)

    def test_a_cancel_with_a_policy_that_does_not_pickle_is_refused(
        self, rt: Runtime
    ) -> None:
        """Before it reaches any task: none is cancelled, and the runtime
        still takes tasks."""

        class Local(FlatTimeout):  # defined here: it does not pickle
            """A policy of one's own that cannot cross processes."""

        task = rt.spawn(_waits_for_stop)
        scope = Scope(rt)
        held = rt.spawn(_waits_for_stop, scope=scope)
        with pytest.raises(TypeError, match="does not pickle"):
            task.cancel(Local(1.0))
        with pytest.raises(TypeError, match="does not pickle"):
            scope.cancel(Local(1.0))
        with pytest.raises(TypeError, match="does not pickle"):
            rt.cancel(Local(1.0))
        for t in (task, held):
            assert t.alive() and t._t.cancelled is None  # Private
        rt.spawn(_waits_for_stop, scope=scope)  # the scope still takes tasks
        rt.spawn(_waits_for_stop)
        assert scope.cancel().join(5.0)
        assert rt.cancel().join(5.0)

    def test_a_cancel_cut_short_in_its_marking_still_wakes_a_join(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rt.spawn(_waits_for_stop)
        interrupted = MagicMock(side_effect=KeyboardInterrupt)
        monkeypatch.setattr(rt, "_cancel_tree", interrupted)  # Private
        with pytest.raises(KeyboardInterrupt):
            rt.cancel()
        assert rt._end_asked.is_set()  # Private
        monkeypatch.undo()
        assert rt.cancel().join(5.0)

    def test_a_runtime_never_started_joins_at_once(self) -> None:
        rt = Runtime(MagicMock(), local_config())
        assert rt.cancel().join(0)


class TestStop:
    def test_an_interrupted_stop_still_stops_rt_io(self, monkeypatch):
        """Ctrl-C in the loop's stop reaches the caller, and rt-io is stopped
        all the same: a second stop() returns at once, so nothing else
        would."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        io_thread = rt._io._thread  # Private: rt-io's thread
        host_stop = rt._host.stop

        def interrupted(timeout: float) -> None:
            host_stop(timeout)
            raise KeyboardInterrupt

        monkeypatch.setattr(rt._host, "stop", interrupted)
        with pytest.raises(KeyboardInterrupt):
            rt.cancel(5.0).join()
        io_thread.join(5.0)
        assert not io_thread.is_alive()

    @pytest.mark.parametrize("timeout", [0.0, 5.0], ids=["spent", "left"])
    def test_rt_io_gets_a_stage_of_its_own(self, monkeypatch, timeout):
        """rt-io's stop waits STAGE_TIMEOUT, though the loop's stop took all
        the time of the stages, and whatever is left of the timeout; not
        IO.stop()'s own default."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        given: list[float] = []
        io_stop = rt._io.stop  # Private: rt-io's stop, wrapped to see its wait
        real_host_stop = LoopHost.stop
        with FakeClock(modules=STOP_CLOCKS) as clock:

            def slow_host_stop(host: LoopHost, wait: float = 5.0) -> bool:
                clock.sleep(1.0)  # the loop's stop takes time before rt-io's
                return real_host_stop(host, 5.0)  # real time for the real loop

            def recorded(wait: float = 5.0) -> bool:
                given.append(wait)
                return io_stop(5.0)  # the real thread gets real time to end

            monkeypatch.setattr(LoopHost, "stop", slow_host_stop)
            monkeypatch.setattr(rt._io, "stop", recorded)
            try:
                rt.cancel(timeout).join()
            finally:
                monkeypatch.undo()
        assert given == [pytest.approx(STAGE_TIMEOUT)]

    def test_stop_ends_the_tasks_still_running(self):
        fn = Parked()
        with Runtime(MagicMock(), local_config()) as rt:
            on_loop = rt.spawn(fn.run)
            on_thread = rt.spawn(_waits_for_stop)
            assert fn.entered.wait(timeout=5.0)

        assert fn.cancelled
        assert not on_loop.alive()
        assert not on_thread.alive()

    def test_shutdown_sets_the_stop_before_cancelling(self):
        """The runtime sets each task's stop before it cancels the task: a
        task that waits for its worker on cancel would otherwise wait for a
        stop that only its end sets."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        fn = JoinsItsWorkerOnCancel()
        t = rt.spawn(fn.run)
        assert fn.entered.wait(timeout=5.0)
        try:
            rt.cancel(5.0).join()  # the deadline is the failure path
            assert not t.alive()
        finally:
            if fn.work is not None:
                fn.work.set()  # release the worker if the test failed
            rt.cancel().join()

    def test_shutdown_releases_work_waiting_on_the_stop(self):
        """The thread waiting on the task's stop holds the loop's default
        executor; unless that stop is set, the loop never ends."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        fn = WaitsOnAThread()
        t = rt.spawn(fn.run)
        assert fn.entered.wait(timeout=5.0)
        try:
            rt.cancel(5.0).join()  # the deadline is the failure path
            assert fn.work is not None and fn.work.is_set()
            assert not t.alive()
        finally:
            if fn.work is not None:
                fn.work.set()  # release the thread if the test failed

    def test_a_task_not_begun_when_stop_comes_never_runs(self):
        """The runtime stopping between a task's spawn and its first step still
        ends it, without calling it."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        release = _hold_loop(rt)
        fn = Parked()
        t = rt.spawn(fn.run)  # its creation is queued behind the hold
        stopper = threading.Thread(target=lambda: rt.cancel().join())
        stopper.start()
        # Its stop, not the runtime's _closing: the cancel sets that first,
        # and marks the task's stop only after the walk
        assert _wait_until(t._t.stop.is_set)  # Private: the cancel reached it

        release.set()
        stopper.join(timeout=5.0)

        assert not stopper.is_alive()
        assert not fn.entered.is_set()
        assert not t.alive()

    def test_spawn_while_the_runtime_stops_is_refused(self):
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        release = _hold_loop(rt)
        stopper = threading.Thread(target=lambda: rt.cancel().join())
        stopper.start()
        # Private: the window in which the cancel has begun but the loop still runs
        assert _wait_until(lambda: rt._closing)

        try:
            with pytest.raises(RuntimeError, match="not running"):
                rt.spawn(_waits_for_stop)
        finally:
            release.set()
            stopper.join(timeout=5.0)

    def test_a_thread_in_a_blocking_call_is_lost(self):
        """join() raises for none and closes the runtime; the thread ends
        when its call returns."""
        fn = IgnoresItsStop()
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        t = rt.spawn(fn)
        assert fn.entered.wait(5.0)
        try:
            rt.cancel(0).join()
            assert t.lost
        finally:
            fn.release.set()
        assert t.join(5.0)

    def test_the_loop_gets_what_is_left_of_the_budget(self, monkeypatch):
        """Time stop() spends before the loop's stop counts against the one
        budget: the loop gets what is left, not the full timeout."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        rt.spawn(Parked().run)
        loop_timeouts: list[float] = []
        real_set, real_host_stop = StopSignal.set, LoopHost.stop
        with FakeClock(modules=STOP_CLOCKS) as clock:

            def slow_set(stop: StopSignal) -> None:
                clock.sleep(0.4)  # stopping tasks takes time before the loop's stop
                real_set(stop)

            def recording_host_stop(host: LoopHost, timeout: float = 5.0) -> None:
                loop_timeouts.append(timeout)
                real_host_stop(host, 5.0)  # the real loop gets real time to end

            monkeypatch.setattr(StopSignal, "set", slow_set)
            monkeypatch.setattr(LoopHost, "stop", recording_host_stop)
            try:
                rt.cancel(1.0).join()
            finally:
                monkeypatch.undo()
        assert loop_timeouts and loop_timeouts[0] < 1.0

    def test_stop_reaches_a_task_spawned_from_another_runtime(self):
        """A task spawned by another runtime's task is this runtime's: its
        cancel() stops it."""
        lg = MagicMock()
        rt_a, rt_b = Runtime(MagicMock(), local_config()), Runtime(lg, local_config())
        rt_a.start()
        rt_b.start()
        onto_b: list[Task] = []
        child, spawned = WaitsForStop(), threading.Event()
        release = threading.Event()

        def spawns_onto_b() -> None:
            onto_b.append(rt_b.spawn(child))
            spawned.set()
            release.wait(10.0)  # stays alive: its end stops nothing

        try:
            rt_a.spawn(spawns_onto_b)
            # The child can enter before spawn() returns to its spawner: both
            assert spawned.wait(5.0)
            assert child.entered.wait(5.0)
            rt_b.cancel(5.0).join()  # the deadline is the failure path
            lg.warning.assert_not_called()
            assert onto_b[0].wait(timeout=0).is_set()
        finally:
            release.set()
            rt_a.cancel().join()
            rt_b.cancel().join()

    def test_a_join_on_the_loop_thread_is_refused(self, rt):
        async def joins() -> None:
            rt.join()

        with pytest.raises(RuntimeError, match="would block the event loop"):
            rt.spawn(joins).wait(timeout=5.0)

    def test_a_join_on_another_loop_is_refused(self, rt):
        """join() blocks its caller: refused in a coroutine on any loop, which
        names the way off it. The runtime runs on."""

        async def joins() -> None:
            rt.join(5.0)

        with pytest.raises(RuntimeError, match="await ajoin"):
            asyncio.run(joins())
        assert rt.spawn(lambda: "runs on").wait(timeout=5.0) == "runs on"

    def test_a_join_refuses_a_negative_timeout(self, rt: Runtime) -> None:
        with pytest.raises(ValueError):
            rt.join(-1)

    @pytest.mark.asyncio
    async def test_a_coroutine_joins_a_runtime(self):
        """ajoin(), on a loop that is not the runtime's: it runs on meanwhile,
        and the runtime is closed once it returns."""
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        try:
            fn = WaitsForStop()
            t = rt.spawn(fn)
            assert fn.entered.wait(5.0)
            await rt.cancel(5.0).ajoin()
            assert (await t).is_set()
            with pytest.raises(RuntimeError, match="runtime is not running"):
                rt.spawn(lambda: None)
        finally:
            await rt.cancel(5.0).ajoin()  # nothing left when an assertion fails

    @pytest.mark.asyncio
    async def test_an_async_with_block_starts_cancels_and_joins(self):
        async with Runtime(MagicMock(), local_config()) as rt:
            assert await rt.spawn(lambda: 42) == 42
        with pytest.raises(RuntimeError, match="runtime is not running"):
            rt.spawn(lambda: None)

    @pytest.mark.asyncio
    async def test_an_error_leaving_the_async_with_block_goes_through(self):
        """As the with block's: the error is the one raised."""
        with pytest.raises(ValueError, match="the block's"):
            async with Runtime(MagicMock(), local_config()) as rt:
                raise ValueError("the block's")
        assert rt._closed.is_set()  # Private: ended all the same

    def test_ajoin_on_the_runtimes_own_loop_is_refused(self, rt):
        """A task on the loop that join() stops cannot await its end."""

        async def joins() -> None:
            await rt.ajoin()

        with pytest.raises(RuntimeError, match="its own loop"):
            rt.spawn(joins).wait(timeout=5.0)

    def test_a_task_ending_its_runtime_does_not_wait_for_itself(self):
        rt = Runtime(MagicMock(), local_config())
        rt.start()
        t = rt.spawn(lambda: rt.cancel(5.0).join())
        assert t.wait(timeout=10.0) is True
        assert rt._closed.is_set()  # Private: the runtime was closed


def _exits() -> None:
    """A callback on the loop that raises SystemExit, as a task's step does
    once the task raises it: asyncio re-raises it out of the loop."""
    raise SystemExit()


class _CleansUpSlowly:
    """Parks; once cancelled, takes a few iterations of the loop to clean up."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.cleaned = threading.Event()
        # Held here: the task parked on it is then reachable from the test.
        # Else the task, its waiter and this event form a cycle nothing
        # holds, which the garbage collector destroys while still pending
        self.parked: asyncio.Event | None = None

    async def run(self) -> None:
        self.parked = asyncio.Event()
        self.entered.set()
        try:
            await self.parked.wait()
        except asyncio.CancelledError:
            for _ in range(3):
                await asyncio.sleep(0)
            self.cleaned.set()
            raise


def _hold_host(host: LoopHost) -> threading.Event:
    """Block the host's loop until the returned event is set. Returns once the
    loop is blocked, so what is scheduled next runs in one iteration, in the
    order scheduled."""
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        held.set()
        release.wait(5.0)  # blocks the loop on purpose

    host.loop.call_soon_threadsafe(hold)
    assert held.wait(5.0)
    return release


def _stop_queued(host: LoopHost) -> threading.Thread:
    """Start host.stop() on a thread of its own; returns once its stop of the
    loop is queued."""
    stopping = threading.Thread(target=host.stop, args=(5.0,))
    stopping.start()
    assert _wait_until(lambda: host._closing)  # Private: stop() begun
    with host._lock:  # Private: stop() queues the loop's stop under it
        pass
    return stopping


class _SchedulesFirst:
    """A host's lock that, the first time it is taken, first has another
    thread schedule *callback* on the host: the first callback, from a task
    ending as the runtime stops, arriving just as stop() takes the lock."""

    def __init__(self, host: LoopHost, callback: Callable[[], object]) -> None:
        self._lock = threading.Lock()
        self._host = host
        self._callback = callback
        self._raced = False

    def __enter__(self) -> None:
        if not self._raced:
            self._raced = True
            racer = threading.Thread(
                target=self._host._schedule, args=(self._callback,)
            )
            racer.start()
            racer.join(5.0)
        self._lock.acquire()

    def __exit__(self, *exc: object) -> None:
        self._lock.release()


class TestLoopHostStop:
    def test_an_exit_just_before_a_stop_still_lets_the_tasks_finish(self):
        """An exit leaves the loop's run with its stop still queued: that stop
        must not end the run that waits for the cancelled tasks to finish."""
        host = LoopHost()
        host.start()
        slow = _CleansUpSlowly()
        asyncio.run_coroutine_threadsafe(slow.run(), host.loop)
        assert slow.entered.wait(5.0)
        release = _hold_host(host)
        try:
            host.loop.call_soon_threadsafe(_exits)
            stopping = _stop_queued(host)
        finally:
            release.set()
        stopping.join(10.0)  # the deadline is the failure path
        assert slow.cleaned.is_set()
        assert host._thread is None  # Private: stop() saw the thread end

    def test_a_stop_run_just_before_an_exit_still_ends_the_loop(self):
        """The loop's stop and an exit in one iteration: the exit leaves
        run_forever(), which forgets the stop on its way out. The loop must
        not be resumed as if no stop had been asked for: no second one comes."""
        host = LoopHost()
        host.start()
        release = _hold_host(host)
        try:
            stopping = _stop_queued(host)
            # Behind the stop, in the same iteration once the hold returns
            host._loop.call_soon_threadsafe(_exits)  # Private: closing refuses
        finally:
            release.set()
        stopping.join(10.0)  # the deadline is the failure path
        assert host._thread is None  # Private: stop() saw the thread end

    def test_a_first_callback_racing_a_stop_does_not_outlive_it(self):
        """A host whose loop never started: a callback scheduled as stop()
        looks for the thread starts the loop, which the stop then ends."""
        host = LoopHost()
        ran = threading.Event()
        host._lock = _SchedulesFirst(host, ran.set)  # Private: the host's lock
        host.stop(5.0)
        thread = host._thread  # Private: the loop's thread, if one started
        assert thread is None or not thread.is_alive()
        assert ran.is_set()  # it ran before the stop
