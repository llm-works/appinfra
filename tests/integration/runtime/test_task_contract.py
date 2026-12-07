# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The Task contract: one set of assertions over every way to get a Task, on
the runtime or through a Scheduler, in a process of its own or not, for a
plain function and an async one. Each way gives the same observable result."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    Pool,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
    StopToken,
    Target,
    Task,
    TaskDone,
    TaskLostError,
    this_task,
    uninterrupted,
)
from tests.helpers.crash import crash

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0

# The ways to get a Task: where it runs, and the kind of function it runs
WAYS = [
    ("runtime", "sync"),
    ("runtime", "async"),
    ("runtime-process", "sync"),
    ("runtime-process", "async"),
    ("scheduler", "sync"),
    ("scheduler", "async"),
    ("scheduler-process", "sync"),
    ("scheduler-process", "async"),
]


# -- what the tasks run: module level, so a process imports them -------------
#
# Each reports "running", which its test waits for before it cancels. An async
# one may still be in that send as the cancel reaches it: the send is inside
# what handles the cancel, so it does the same wherever the cancel lands.


def cooperative(report: Chan[Any]) -> None:
    """Runs until stopped, then reports it is stopping, its last act."""
    report.send("running")
    this_task().token.wait()
    report.send("stopping")  # unbounded: a send never waits, stopped or not


async def acooperative(report: Chan[Any]) -> None:
    """Parks until cancelled, then reports it is stopping, its last act."""
    try:
        await report.asend("running")
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        await report.asend("stopping")
        raise


def returns_stopped(report: Chan[Any]) -> str:
    """Runs until stopped, then returns a value."""
    report.send("running")
    this_task().token.wait()
    return "finished"


async def areturns_stopped(report: Chan[Any]) -> str:
    """Parks until cancelled, catches the cancel and returns a value."""
    with contextlib.suppress(asyncio.CancelledError):
        await report.asend("running")
        await asyncio.Event().wait()
    return "finished"


def ends_on_stop(report: Chan[Any]) -> None:
    """Waits on a channel nothing sends to: its stop ends the wait, with
    StoppedError, which ends the function."""
    report.send("running")
    Chan[None](0).recv()


async def aends_on_stop(report: Chan[Any]) -> None:
    """Parks until cancelled, and lets the cancel end it."""
    await report.asend("running")
    await asyncio.Event().wait()


def fails_stopping(report: Chan[Any]) -> None:
    """Runs until stopped, then fails with an error of its own."""
    report.send("running")
    this_task().token.wait()
    raise ValueError("failed while stopping")


async def afails_stopping(report: Chan[Any]) -> None:
    """Parks until cancelled, then fails with an error of its own."""
    try:
        await report.asend("running")
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise ValueError("failed while stopping") from None


@uninterrupted
async def afinishes_its_step(report: Chan[Any]) -> str:
    """Told to stop by its token alone: waits for it on an await a cancel
    would end, awaits on after it, and returns a value."""
    token = this_task().token
    await report.asend("running")
    await token.stopped()
    await asyncio.sleep(0)  # an await after the stop: nothing ends it either
    await report.asend("stopping")
    return "finished"


def ignores_stop(report: Chan[Any]) -> None:
    """Never looks at its token: only a hard stop ends it."""
    report.send("running")
    while True:
        pass


@uninterrupted
async def aignores_stop(report: Chan[Any]) -> None:
    """Told by its token alone, and never looks at it."""
    await report.asend("running")
    await asyncio.Event().wait()


async def aholds_its_cancel(report: Chan[Any]) -> None:
    """Handles its cancel with a wait nothing ends."""
    try:
        await report.asend("running")
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        await report.asend("stopping")
        await asyncio.Event().wait()


def reports_its_id(report: Chan[Any]) -> None:
    report.send(this_task().id)


async def areports_its_id(report: Chan[Any]) -> None:
    await report.asend(this_task().id)


def lg_name() -> str:
    return this_task().lg.name


async def alg_name() -> str:
    return this_task().lg.name


FUNCTIONS: dict[str, dict[str, Callable[..., Any]]] = {
    "lg_name": {"sync": lg_name, "async": alg_name},
    "reports_its_id": {"sync": reports_its_id, "async": areports_its_id},
    "ignores_stop": {"sync": ignores_stop, "async": aignores_stop},
    "holds_its_cancel": {"async": aholds_its_cancel},
    "cooperative": {"sync": cooperative, "async": acooperative},
    "returns_stopped": {"sync": returns_stopped, "async": areturns_stopped},
    "ends_on_stop": {"sync": ends_on_stop, "async": aends_on_stop},
    "fails_stopping": {"sync": fails_stopping, "async": afails_stopping},
    "finishes_its_step": {"async": afinishes_its_step},
}


# -- the ways to get a Task ----------------------------------------------------


class Ways:
    """Spawns a function the way under test, on one runtime and, for the
    scheduler's ways, one scheduler made on first use."""

    def __init__(self, rt: Runtime, way: str, flavor: str) -> None:
        self.rt = rt
        self.way = way
        self.flavor = flavor
        self._sched: Scheduler | None = None

    @property
    def sched(self) -> Scheduler:
        if self._sched is None:
            self._sched = Scheduler(self.rt, SchedulerPolicy(max_workers=2))
        return self._sched

    def spawn(self, what: str, *args: Any, done: Chan[Any] | None = None) -> Task:
        fn = FUNCTIONS[what][self.flavor]
        if self.way == "runtime":
            return self.rt.spawn(fn, *args, done=done)
        if self.way == "runtime-process":
            return self.rt.spawn(fn, *args, done=done, target=Target.ISOLATED)
        if self.way == "scheduler":
            return self.sched.spawn(fn, *args, done=done)
        return self.sched.spawn(fn, *args, done=done, target=Target.ISOLATED)

    def gated(self, pool: Pool, what: str, *args: Any) -> Task | None:
        """As spawn(), through *pool*, which is in front of what the way
        spawns on (spawner()): None if it has no slot free."""
        fn = FUNCTIONS[what][self.flavor]
        return pool.try_spawn(fn, *args, target=self.target)

    @property
    def target(self) -> Target:
        """The target of the way's tasks."""
        isolated = self.way.endswith("-process")
        return Target.ISOLATED if isolated else Target.LOCAL

    def spawner(self) -> Runtime | Scheduler:
        """What the way spawns on: the runtime, or its scheduler."""
        return self.rt if self.way.startswith("runtime") else self.sched


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into processes, which a
    mock cannot be."""
    runtime = Runtime(LoggerFactory.create_root(LogConfig.from_params(level="warning")))
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


@pytest.fixture(params=WAYS, ids=lambda way: "-".join(way))
def ways(request: pytest.FixtureRequest, rt: Runtime) -> Ways:
    way, flavor = request.param
    return Ways(rt, way, flavor)


@pytest.fixture(
    params=[way for way in WAYS if way[1] == "async"], ids=lambda way: "-".join(way)
)
def async_ways(request: pytest.FixtureRequest, rt: Runtime) -> Ways:
    """The ways that run an async function: what only one can do."""
    way, flavor = request.param
    return Ways(rt, way, flavor)


def _hard_stops(way: tuple[str, str]) -> bool:
    """True if a hard stop ends what *way* runs: a process, or an async
    function. Nothing ends a function on a thread but its return."""
    return way[0].endswith("-process") or way[1] == "async"


@pytest.fixture(
    params=[way for way in WAYS if _hard_stops(way)], ids=lambda way: "-".join(way)
)
def hard_ways(request: pytest.FixtureRequest, rt: Runtime) -> Ways:
    """The ways a hard stop ends."""
    way, flavor = request.param
    return Ways(rt, way, flavor)


@pytest.fixture(
    params=[way for way in WAYS if way[0].startswith("runtime")],
    ids=lambda way: "-".join(way),
)
def runtime_ways(request: pytest.FixtureRequest, rt: Runtime) -> Ways:
    """The ways that spawn on the runtime itself."""
    way, flavor = request.param
    return Ways(rt, way, flavor)


def next_on(chan: Chan[Any]) -> Any:
    return chan.recv(timeout=DUE)


def hook_fails() -> None:
    """A hook on a task's end that breaks its rule not to raise."""
    raise ValueError("hook failed")


# -- the contract --------------------------------------------------------------


class TestCancel:
    def test_the_task_ends_once_its_function_has(self, ways: Ways) -> None:
        """Its last act, reported on the Chan its end goes to, comes before
        the end: the Task does not end while its function still runs."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report, done=report)
        assert next_on(report) == "running"
        task.cancel()
        assert next_on(report) == "stopping"
        assert isinstance(next_on(report), TaskDone)

    # A cancelled task ends with what its function did: the three cases below

    def test_a_function_returning_after_its_stop_gives_its_result(
        self, ways: Ways
    ) -> None:
        report: Chan[Any] = Chan(None)
        task = ways.spawn("returns_stopped", report)
        assert next_on(report) == "running"
        task.cancel()
        assert task.wait(DUE) == "finished"

    def test_a_function_ended_by_its_stop_ends_the_task_stopped(
        self, ways: Ways
    ) -> None:
        """Ended by the stop's own signal: a wait the stop ended, or the
        cancel at its await."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("ends_on_stop", report)
        assert next_on(report) == "running"
        task.cancel()
        with pytest.raises(StoppedError):
            task.wait(DUE)

    def test_an_error_raised_while_stopping_is_the_outcome(self, ways: Ways) -> None:
        """A failure while stopping is never lost: the task ends with the
        error its function raised, not as stopped."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("fails_stopping", report)
        assert next_on(report) == "running"
        task.cancel()
        with pytest.raises(ValueError, match="failed while stopping"):
            task.wait(DUE)

    def test_cancel_returns_the_task(self, ways: Ways) -> None:
        """For chaining: cancel it, then wait for its end."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("returns_stopped", report)
        assert next_on(report) == "running"
        assert task.cancel() is task
        assert task.wait(DUE) == "finished"


class TestUninterrupted:
    """An @uninterrupted async function is told to stop as a plain function
    is: by its token, which it awaits (stopped()), and by nothing raised."""

    def test_a_cancel_stops_its_token_and_interrupts_no_await(
        self, async_ways: Ways
    ) -> None:
        """The await it is parked on ends with the stop, as True, and the
        awaits after it run: the task ends with what the function returns."""
        report: Chan[Any] = Chan(None)
        task = async_ways.spawn("finishes_its_step", report)
        assert next_on(report) == "running"
        task.cancel()
        assert next_on(report) == "stopping"
        assert task.wait(DUE) == "finished"

    def test_its_task_ends_once_it_has(self, async_ways: Ways) -> None:
        report: Chan[Any] = Chan(None)
        task = async_ways.spawn("finishes_its_step", report, done=report)
        assert next_on(report) == "running"
        assert task.join(0) is False
        task.cancel()
        assert next_on(report) == "stopping"
        assert isinstance(next_on(report), TaskDone)


class TestKill:
    """kill() is the hard stop of one task, for a function that does not
    comply with its stop: a signal for a process, an interruption for an
    async function. A function on a thread is told, and declared lost."""

    def test_it_ends_a_function_that_ignores_its_stop(self, hard_ways: Ways) -> None:
        ways = hard_ways
        report: Chan[Any] = Chan(None)
        task = ways.spawn("ignores_stop", report)
        assert next_on(report) == "running"
        task.cancel()
        assert task.join(0) is False
        task.kill()
        with pytest.raises(StoppedError):
            task.wait(DUE)

    def test_it_tells_the_task_to_stop_as_well(self, hard_ways: Ways) -> None:
        """Without a cancel before it: the token is stopped by the kill, and
        the task ends as stopped."""
        ways = hard_ways
        report: Chan[Any] = Chan(None)
        task = ways.spawn("ignores_stop", report)
        assert next_on(report) == "running"
        assert task.kill() is task
        with pytest.raises(StoppedError):
            task.wait(DUE)

    def test_the_task_ends_once_its_function_has(self, hard_ways: Ways) -> None:
        ways = hard_ways
        report: Chan[Any] = Chan(None)
        task = ways.spawn("ignores_stop", report, done=report)
        assert next_on(report) == "running"
        task.kill()
        done = next_on(report)
        assert isinstance(done, TaskDone)
        assert not task.alive()

    def test_on_an_ended_task_it_does_nothing(self, ways: Ways) -> None:
        report: Chan[Any] = Chan(None)
        task = ways.spawn("returns_stopped", report)
        assert next_on(report) == "running"
        assert task.cancel().wait(DUE) == "finished"
        task.kill()
        task.kill()
        assert task.wait(DUE) == "finished"

    def test_a_function_on_a_thread_is_lost(self, rt: Runtime) -> None:
        """Nothing is raised in it: its token is stopped, and it is declared
        lost at once. It has ended then, whatever it goes on to return."""
        entered, release = threading.Event(), threading.Event()
        told: list[bool] = []

        def deaf() -> str:
            entered.set()
            release.wait()
            told.append(this_task().token.is_set())
            return "finished"

        task = rt.spawn(deaf)
        assert entered.wait(DUE)
        try:
            task.kill()
            assert task.lost
            assert task.join(0) is True
        finally:
            release.set()
        task._t.join(DUE)  # Private: its thread, until the function returned
        assert told == [True]
        with pytest.raises(TaskLostError):
            task.wait(0)

    def test_it_interrupts_the_handling_of_a_cancel(self, async_ways: Ways) -> None:
        """A cancel reaches an async function once; a kill interrupts it
        again, where it handles that cancel."""
        report: Chan[Any] = Chan(None)
        task = async_ways.spawn("holds_its_cancel", report)
        assert next_on(report) == "running"
        task.cancel()
        assert next_on(report) == "stopping"
        task.kill()
        with pytest.raises(StoppedError):
            task.wait(DUE)


class TestShutdown:
    def test_it_hard_stops_a_function_that_ignores_its_stop(
        self, runtime_ways: Ways
    ) -> None:
        """A process is killed at once, with no signal before it and no
        grace; an async function is interrupted."""
        if not _hard_stops((runtime_ways.way, runtime_ways.flavor)):
            return  # nothing ends a function on a thread: the test below
        report: Chan[Any] = Chan(None)
        task = runtime_ways.spawn("ignores_stop", report)
        assert next_on(report) == "running"
        runtime_ways.rt.shutdown(0)
        assert not task.alive()
        with pytest.raises(StoppedError):
            task.wait(0)

    def test_a_thread_that_ignores_its_stop_is_lost(self, rt: Runtime) -> None:
        """It is left running and leaves the runtime: shutdown() raises for
        none, and says so in a warning."""
        entered, release = threading.Event(), threading.Event()

        def deaf() -> None:
            entered.set()
            release.wait()

        task = rt.spawn(deaf, name="deaf")
        assert entered.wait(DUE)
        try:
            rt.shutdown(0)
            assert task.lost and not task.alive()
        finally:
            release.set()
        assert task.join(DUE)


class TestIdentity:
    def test_the_function_sees_its_handles_id(self, runtime_ways: Ways) -> None:
        """this_task().id in the function is Task.id, in a child process too."""
        report: Chan[Any] = Chan(None)
        task = runtime_ways.spawn("reports_its_id", report)
        assert next_on(report) == task.id
        task.wait(DUE)


class TestJoin:
    def test_join_is_true_only_once_the_function_has_ended(self, ways: Ways) -> None:
        """False while the function runs. True only after its last act, which
        is on the Chan by then: nothing is left to wait for."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        assert task.join(0) is False
        task.cancel()
        assert task.join(DUE) is True
        assert report.recv(timeout=0) == "stopping"
        assert not task.alive()

    def test_join_never_raises_the_outcome(self, ways: Ways) -> None:
        """The task failed: join() says it has ended, wait() raises why."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("fails_stopping", report)
        assert next_on(report) == "running"
        task.cancel()
        assert task.join(DUE) is True
        with pytest.raises(ValueError, match="failed while stopping"):
            task.wait(DUE)

    def test_a_task_whose_end_goes_to_a_done_chan_is_joined(self, ways: Ways) -> None:
        """wait() refuses such a task, its outcome being the Chan's; join()
        gives no outcome, and waits for it as for any."""
        report: Chan[Any] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        task = ways.spawn("cooperative", report, done=done)
        assert next_on(report) == "running"
        assert task.cancel().join(DUE) is True
        assert isinstance(next_on(done), TaskDone)

    def test_a_coroutine_joins_a_task(self, ways: Ways) -> None:
        """ajoin(), from a task on the runtime's loop: False at once while
        the function runs, True once it has ended, its outcome not raised."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("fails_stopping", report)
        assert next_on(report) == "running"

        async def joins() -> tuple[bool, bool]:
            running = await task.ajoin(0)
            task.cancel()
            return running, await task.ajoin(DUE)

        assert ways.rt.spawn(joins).wait(DUE) == (False, True)

    def test_a_blocking_wait_is_refused_on_any_loop(self, ways: Ways) -> None:
        """wait() and join() on a running task, in a coroutine on a loop that
        is not the runtime's: refused, naming the async form, as on its own."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"

        async def blocks() -> None:
            with pytest.raises(RuntimeError, match=r"await task\.ajoin\(\)"):
                task.join(DUE)
            with pytest.raises(RuntimeError, match="await task"):
                task.wait(DUE)
            assert task.join(0) is False  # nothing to wait for: allowed

        try:
            asyncio.run(blocks())
        finally:
            task.cancel().join(DUE)

    def test_an_ended_task_is_collected_on_any_loop(self, ways: Ways) -> None:
        """Nothing is waited for: join() and wait() answer on a loop too."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("returns_stopped", report)
        assert next_on(report) == "running"
        assert task.cancel().join(DUE) is True

        async def collects() -> tuple[bool, Any]:
            return task.join(DUE), task.wait(DUE)

        assert asyncio.run(collects()) == (True, "finished")


class TestEndHook:
    """Task._when_ended(), private: the runtime's own hook on a task's end,
    which ``await task`` and a Pool's slot rest on."""

    def test_it_is_called_once_after_the_functions_last_act(self, ways: Ways) -> None:
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        task._when_ended(lambda: report.send("ended", timeout=0))
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"
        # Once: a hook on the ended task runs at once, on this thread, and
        # nothing came between the first call and its message
        assert task.join(DUE) is True
        task._when_ended(lambda: report.send("at once", timeout=0))
        assert report.recv(timeout=0) == "at once"

    def test_an_unregistered_hook_is_not_called(self, ways: Ways) -> None:
        """Hooks are called in the order they were registered: the one
        unregistered would have sent before the one after it."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        forget = task._when_ended(lambda: report.send("forgotten", timeout=0))
        task._when_ended(lambda: report.send("ended", timeout=0))
        forget()
        forget()  # twice is harmless
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"

    def test_a_hook_that_raises_stops_neither_the_next_nor_the_done_send(
        self, ways: Ways
    ) -> None:
        """A hook must not raise; one that does is logged, and the task's
        end still reaches the hooks after it and its done Chan."""
        report: Chan[Any] = Chan(None)
        done: Chan[TaskDone] = Chan(None)
        task = ways.spawn("cooperative", report, done=done)
        assert next_on(report) == "running"
        task._when_ended(hook_fails)
        task._when_ended(lambda: report.send("ended", timeout=0))
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"
        assert isinstance(next_on(done), TaskDone)

    def test_the_task_has_not_ended_until_its_hooks_have_run(self, ways: Ways) -> None:
        """While a hook runs, join() answers that the task still runs, and a
        hook registered then comes after it: whoever sees the end sees what
        the hooks did, a Pool's slot given back among it."""
        report: Chan[Any] = Chan(None)
        task = ways.spawn("cooperative", report)
        assert next_on(report) == "running"
        running, release = threading.Event(), threading.Event()
        order: list[str] = []

        def parks() -> None:  # Breaks the rule not to block: holds the end open
            running.set()
            release.wait(DUE)
            order.append("first")

        task._when_ended(parks)
        task.cancel()
        assert running.wait(DUE)
        try:
            assert task.join(0) is False
            task._when_ended(lambda: order.append("second"))
            assert order == []
        finally:
            release.set()
        assert task.join(DUE) is True
        assert order == ["first", "second"]

    def test_it_is_called_for_a_process_that_was_killed(self, rt: Runtime) -> None:
        """No code of the function's runs then: the runtime sees the end."""
        report: Chan[Any] = Chan(None)
        task = rt.spawn(cooperative, report, target=Target.ISOLATED)
        assert next_on(report) == "running"
        task._when_ended(lambda: report.send("ended", timeout=0))
        process = task.process
        assert process is not None
        crash(process)
        assert next_on(report) == "ended"
        assert task.join(DUE) is True


class TestPool:
    """A Pool in front of each way: its slot is held as long as the function
    runs, whatever runs it."""

    def test_a_slot_comes_back_once_the_function_has_ended(self, ways: Ways) -> None:
        """Held while the function runs, its stop included. Back by the time
        a hook registered after the pool's own is called, which is after the
        function's last act."""
        pool = Pool(ways.spawner(), 1)
        report: Chan[Any] = Chan(None)
        task = ways.gated(pool, "cooperative", report)
        assert task is not None
        assert next_on(report) == "running"
        assert ways.gated(pool, "cooperative", report) is None
        task._when_ended(lambda: report.send("ended", timeout=0))
        task.cancel()
        assert next_on(report) == "stopping"
        assert next_on(report) == "ended"
        again = ways.gated(pool, "cooperative", report)
        assert again is not None
        assert next_on(report) == "running"
        assert again.cancel().join(DUE) is True

    def test_it_passes_the_tasks_logger_suffix_on(self, ways: Ways) -> None:
        """derive_lg reaches what the pool is in front of: the task logs
        under it, whatever runs it."""
        pool = Pool(ways.spawner(), 1)
        fn = FUNCTIONS["lg_name"][ways.flavor]
        task = pool.spawn(fn, derive_lg="fetch", target=ways.target)
        assert task.wait(DUE).endswith("/fetch")


# -- a stop through the parent -------------------------------------------------
#
# A child's token derives from its parent's: the parent's end stops it, and so
# does the parent's cancel. Each parent spawns its child as its own task and
# hands it out once the child runs.


def returns_its_child(fn: Callable[..., Any], report: Chan[Any]) -> Task:
    """Ends once its child, given its token, runs: its end stops the child's."""
    child = this_task().spawn(fn, report, token=this_task().token)
    assert report.recv(timeout=DUE) == "running"
    return child


async def areturns_its_child(fn: Callable[..., Any], report: Chan[Any]) -> Task:
    """returns_its_child(), on the loop."""
    child = this_task().spawn(fn, report, token=this_task().token)
    assert await report.arecv(timeout=DUE) == "running"
    return child


def keeps_its_child(
    fn: Callable[..., Any], report: Chan[Any], children: Chan[Task]
) -> None:
    """Hands out its child, given its token, then runs until stopped."""
    children.send(this_task().spawn(fn, report, token=this_task().token))
    this_task().token.wait(DUE)


async def akeeps_its_child(
    fn: Callable[..., Any], report: Chan[Any], children: Chan[Task]
) -> None:
    """keeps_its_child(), on the loop: parks until cancelled."""
    await children.asend(this_task().spawn(fn, report, token=this_task().token))
    await asyncio.Event().wait()


RETURNING = {"sync": returns_its_child, "async": areturns_its_child}
KEEPING = {"sync": keeps_its_child, "async": akeeps_its_child}


@pytest.mark.parametrize("parent", ["sync", "async"])
class TestParentStop:
    """A stop that reaches an async function through its parent is the stop
    its own cancel() is: it is interrupted at the await it is parked on, also
    one the runtime does not own."""

    def test_an_async_child_is_interrupted_when_its_parent_ends(
        self, rt: Runtime, parent: str
    ) -> None:
        report: Chan[Any] = Chan(None)
        child = rt.spawn(RETURNING[parent], acooperative, report).wait(DUE)
        assert next_on(report) == "stopping"
        with pytest.raises(StoppedError):
            child.wait(DUE)

    def test_an_async_child_is_interrupted_when_its_parent_is_cancelled(
        self, rt: Runtime, parent: str
    ) -> None:
        report: Chan[Any] = Chan(None)
        children: Chan[Task] = Chan(None)
        task = rt.spawn(KEEPING[parent], acooperative, report, children)
        child = children.recv(timeout=DUE)
        assert next_on(report) == "running"
        task.cancel()
        assert next_on(report) == "stopping"
        with pytest.raises(StoppedError):
            child.wait(DUE)

    def test_an_uninterrupted_child_has_its_token_alone_when_its_parent_ends(
        self, rt: Runtime, parent: str
    ) -> None:
        report: Chan[Any] = Chan(None)
        child = rt.spawn(RETURNING[parent], afinishes_its_step, report).wait(DUE)
        assert next_on(report) == "stopping"
        assert child.wait(DUE) == "finished"

    def test_an_uninterrupted_child_has_its_token_alone_when_its_parent_is_cancelled(
        self, rt: Runtime, parent: str
    ) -> None:
        report: Chan[Any] = Chan(None)
        children: Chan[Task] = Chan(None)
        task = rt.spawn(KEEPING[parent], afinishes_its_step, report, children)
        child = children.recv(timeout=DUE)
        assert next_on(report) == "running"
        task.cancel()
        assert next_on(report) == "stopping"
        assert child.wait(DUE) == "finished"


# -- a Scheduler job and the task that spawned it ------------------------------
#
# A job is a task as any other: a peer of the task that spawned it, which stops
# with that task only if spawn() is given its token.


def returns_what_it_gets(report: Chan[Any], gate: Chan[str]) -> str:
    """Waits for a value on *gate* and returns it; stopped first, the wait
    ends with StoppedError."""
    report.send("running")
    return gate.recv(timeout=DUE)


def returns_its_job(
    sched: Scheduler,
    token: StopToken | None,
    fn: Callable[..., Any],
    report: Chan[Any],
    *args: Any,
) -> Task:
    """Ends once its job runs."""
    job = sched.spawn(fn, report, *args, token=token)
    assert report.recv(timeout=DUE) == "running"
    return job


def returns_its_own_job(
    sched: Scheduler, fn: Callable[..., Any], report: Chan[Any]
) -> Task:
    """returns_its_job(), the job given this task's token."""
    return returns_its_job(sched, this_task().token, fn, report)


def told_to_stop(report: Chan[Any]) -> bool:
    """Reports once running, then: True once told to stop."""
    report.send("running")
    return this_task().token.wait(DUE / 3)


def waits_for_a_task(report: Chan[Any]) -> bool:
    """What the told_to_stop() it spawns returns: a Task's wait does not end
    with this task's own stop."""
    told: bool = this_task().spawn(told_to_stop, report).wait(DUE)
    return told


class TestSchedulerJobParent:
    def test_the_runtimes_stop_tells_a_task_a_job_spawned(self, rt: Runtime) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[Any] = Chan(None)
        job = sched.spawn(waits_for_a_task, report)
        assert next_on(report) == "running"
        rt.shutdown(timeout=DUE)
        assert job.wait(0) is True

    def test_a_job_runs_on_when_the_task_that_spawned_it_ends(
        self, rt: Runtime
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[Any] = Chan(None)
        gate: Chan[str] = Chan(None)
        job = rt.spawn(
            returns_its_job, sched, None, returns_what_it_gets, report, gate
        ).wait(DUE)
        gate.send("go")
        assert job.wait(DUE) == "go"

    def test_a_job_given_its_spawning_tasks_token_stops_when_it_ends(
        self, rt: Runtime
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[Any] = Chan(None)
        job = rt.spawn(returns_its_own_job, sched, cooperative, report).wait(DUE)
        assert next_on(report) == "stopping"
        job.wait(DUE)

    def test_a_job_given_a_token_runs_on_when_the_task_that_spawned_it_ends(
        self, rt: Runtime
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[Any] = Chan(None)
        gate: Chan[str] = Chan(None)
        job = rt.spawn(
            returns_its_job, sched, StopToken(), returns_what_it_gets, report, gate
        ).wait(DUE)
        gate.send("go")
        assert job.wait(DUE) == "go"

    def test_a_job_given_a_token_stops_with_that_token(self, rt: Runtime) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        report: Chan[Any] = Chan(None)
        token = StopToken()
        job = sched.spawn(cooperative, report, token=token)
        assert next_on(report) == "running"
        token.stop()
        assert next_on(report) == "stopping"
        job.wait(DUE)
