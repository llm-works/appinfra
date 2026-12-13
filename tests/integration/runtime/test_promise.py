# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Promise across threads, event loops and processes, and Task._on_end(), which
settles one from a task's end."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    Promise,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    StoppedError,
    Target,
    Task,
    TaskDone,
    aselect,
    select,
    this_task,
)
from appinfra.runtime import ChanRecv as Recv
from appinfra.runtime import ChanSend as Send
from tests.helpers.lg import quiet_lg
from tests.helpers.loop_clock import hold_clock, settled
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


def waiting(promise: Promise[Any]) -> int:
    """Private: how many waits are parked on *promise*, here and from afar."""
    return len(promise._chan._state.receivers)


def in_flight(promise: Promise[Any]) -> int:
    """Private: how many values handed to a wait are not yet confirmed kept."""
    return promise._chan._state.inflight


def waiter(promise: Promise[int], got: Chan[object]) -> threading.Thread:
    """A started thread that waits on *promise* and sends what it got to *got*."""

    def wait() -> None:
        try:
            got.send(promise.wait(DUE))
        except BaseException as e:
            got.send(e)

    thread = threading.Thread(target=wait)
    thread.start()
    return thread


async def parked(promise: Promise[Any], turns: int = 5) -> None:
    """Run the loop until one await is parked on *promise*, within *turns*
    passes: asyncio.wait_for() runs what it bounds in a task of its own before
    Python 3.12, which starts a pass later."""
    for _ in range(turns):
        if waiting(promise):
            break
        await asyncio.sleep(0)
    assert waiting(promise) == 1


def joined(thread: threading.Thread) -> None:
    """Join *thread*, which is to end now; fail if it has not by the deadline."""
    thread.join(DUE)
    assert not thread.is_alive()


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A running runtime, shut down as the test ends."""
    with Runtime(quiet_lg(), local_config()) as runtime:
        yield runtime


class TestBlockingWaits:
    def test_every_waiting_thread_gets_the_value(self) -> None:
        promise: Promise[int] = Promise()
        got: Chan[object] = Chan(None)
        threads = [waiter(promise, got) for _ in range(3)]
        promise.settle(42)
        assert [got.recv(DUE) for _ in threads] == [42, 42, 42]
        for thread in threads:
            joined(thread)
        assert waiting(promise) == 0
        assert in_flight(promise) == 0

    def test_every_waiting_thread_has_the_error_raised(self) -> None:
        promise: Promise[int] = Promise()
        got: Chan[object] = Chan(None)
        threads = [waiter(promise, got) for _ in range(2)]
        error = ValueError("broken")
        promise.fail(error)
        assert [got.recv(DUE) for _ in threads] == [error, error]
        for thread in threads:
            joined(thread)

    def test_a_close_of_its_chan_leaves_a_waiting_thread_waiting(self) -> None:
        """Private: a close of the Chan is ignored. A plain Chan's close ends a
        parked receive with ClosedError; this one's waits on for the value."""
        promise: Promise[int] = Promise()
        got: Chan[object] = Chan(None)
        thread = waiter(promise, got)
        # Nothing signals that a thread has parked in a wait: polled, to a deadline
        assert wait_until(lambda: waiting(promise) == 1 or not thread.is_alive(), DUE)
        promise._chan.close()
        promise.settle(1)
        assert got.recv(DUE) == 1
        joined(thread)

    def test_one_of_two_settles_at_once_wins_for_every_reader(self) -> None:
        """Two threads released together: one value is kept, and each of them
        reads that one."""
        promise: Promise[int] = Promise()
        go = threading.Barrier(2)
        read: Chan[int] = Chan(None)

        def settle(value: int) -> None:
            go.wait(DUE)
            promise.settle(value)
            read.send(promise.wait(0))

        threads = [threading.Thread(target=settle, args=(n,)) for n in (1, 2)]
        for thread in threads:
            thread.start()
        seen = {read.recv(DUE) for _ in threads}
        for thread in threads:
            joined(thread)
        assert seen == {promise.wait(0)}

    def test_a_wait_timed_out_leaves_no_waiter(self) -> None:
        promise: Promise[int] = Promise()
        with pytest.raises(TimeoutError):
            promise.wait(0.01)  # nothing settles it: the timeout is the path tested
        assert waiting(promise) == 0
        assert not promise.is_settled()

    def test_a_stop_of_the_waiting_task_ends_its_wait(self, rt: Runtime) -> None:
        """As every wait on a Chan: the task is told to stop, and returns."""
        promise: Promise[int] = Promise()
        task = rt.spawn(lambda: promise.wait(stop=this_task().stop))
        # Nothing signals that a thread has parked in a wait: polled, to a deadline
        assert wait_until(lambda: waiting(promise) > 0 or not task.alive(), DUE)
        assert waiting(promise) == 1
        task.cancel()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert waiting(promise) == 0
        assert not promise.is_settled()

    @pytest.mark.asyncio
    async def test_a_wait_that_would_block_a_loop_is_refused(self) -> None:
        promise: Promise[int] = Promise()
        with pytest.raises(RuntimeError, match="await the promise"):
            promise.wait(DUE)
        with pytest.raises(TimeoutError):
            promise.wait(0)
        assert waiting(promise) == 0
        promise.settle(1)
        assert promise.wait(DUE) == 1  # settled: nothing to block on


class TestAwait:
    @pytest.mark.asyncio
    async def test_a_settled_promise_is_awaited_without_a_wait(self) -> None:
        promise: Promise[int] = Promise()
        promise.settle(42)
        assert await promise == 42
        assert waiting(promise) == 0

    @pytest.mark.asyncio
    async def test_a_second_await_gives_the_value_it_read(self) -> None:
        promise: Promise[int] = Promise()
        promise.settle(42)
        assert await promise == 42
        assert await promise == 42

    @pytest.mark.asyncio
    async def test_every_await_gets_the_value(self) -> None:
        promise: Promise[int] = Promise()

        async def read() -> int:
            return await promise

        both = asyncio.gather(read(), read())
        await asyncio.sleep(0)  # both are waiting by now
        assert waiting(promise) == 2
        promise.settle(42)
        assert await asyncio.wait_for(both, DUE) == [42, 42]
        assert waiting(promise) == 0
        assert in_flight(promise) == 0

    @pytest.mark.asyncio
    async def test_an_await_has_the_error_raised(self) -> None:
        promise: Promise[int] = Promise()
        asyncio.get_running_loop().call_soon(promise.fail, ValueError("broken"))
        with pytest.raises(ValueError, match="broken"):
            await asyncio.wait_for(promise, DUE)

    @pytest.mark.asyncio
    async def test_a_settle_from_another_thread_ends_the_await(self) -> None:
        promise: Promise[int] = Promise()
        awaiting = asyncio.ensure_future(promise._awaited())
        await asyncio.sleep(0)  # it waits by now
        settler = threading.Thread(target=promise.settle, args=(42,))
        settler.start()
        assert await asyncio.wait_for(awaiting, DUE) == 42
        joined(settler)

    @pytest.mark.asyncio
    async def test_an_await_timed_out_leaves_no_waiter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        advance = hold_clock(monkeypatch)
        promise: Promise[int] = Promise()
        awaiting = asyncio.ensure_future(asyncio.wait_for(promise, 1.0))
        await parked(promise)
        advance(1.0)
        with pytest.raises(asyncio.TimeoutError):
            # Before Python 3.12, wait_for() cancels its own task and waits for
            # it to end: 6 passes there, 3 after
            await settled(awaiting, turns=10)
        assert waiting(promise) == 0
        assert not promise.is_settled()


def selecting(*cases: Recv, got: Chan[object]) -> threading.Thread:
    """A started thread that selects among *cases* and sends what it got, or
    what was raised, to *got*."""

    def run() -> None:
        try:
            got.send(select(*cases, timeout=DUE))
        except BaseException as e:
            got.send(e)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


# An error of each type a select raises for its own outcomes
SELECTS_OWN = [TimeoutError("gave up"), StoppedError("stopped"), ChanClosedError("x")]


class TestSelect:
    def test_a_settled_promise_is_ready_at_once(self) -> None:
        promise: Promise[int] = Promise()
        promise.settle(42)
        assert select(Recv(promise), timeout=0) == (0, promise)
        assert select(Recv(promise), timeout=0) == (0, promise)  # it is not taken
        assert promise.wait(0) == 42

    @pytest.mark.parametrize("error", SELECTS_OWN, ids=lambda e: type(e).__name__)
    def test_a_failed_promise_is_ready_and_keeps_its_error(
        self, error: Exception
    ) -> None:
        """Its error is wait()'s to raise: out of a select, one of these would
        say that the select ran out, was stopped, or found a Chan closed."""
        promise: Promise[int] = Promise()
        promise.fail(error)
        assert select(Recv(Chan(0)), Recv(promise), timeout=0) == (1, promise)
        with pytest.raises(type(error)) as raised:
            promise.wait(0)
        assert raised.value is error
        assert getattr(error, "index", None) is None

    def test_one_not_settled_is_not_ready(self) -> None:
        promise: Promise[int] = Promise()
        other: Chan[str] = Chan(1)
        with pytest.raises(TimeoutError):
            select(Recv(promise), timeout=0)
        other.send("x")
        assert select(Recv(promise), Recv(other), timeout=0) == (1, "x")
        assert waiting(promise) == 0

    def test_a_settle_completes_every_select_waiting_on_it(self) -> None:
        promise: Promise[int] = Promise()
        other: Chan[str] = Chan(0)
        got: Chan[object] = Chan(2)
        threads = [selecting(Recv(other), Recv(promise), got=got) for _ in range(2)]
        assert wait_until(lambda: waiting(promise) == 2, DUE)
        promise.settle(42)
        assert [got.recv(DUE), got.recv(DUE)] == [(1, promise), (1, promise)]
        for thread in threads:
            joined(thread)
        assert in_flight(promise) == 0
        assert len(other._state.receivers) == 0

    @pytest.mark.parametrize("error", SELECTS_OWN, ids=lambda e: type(e).__name__)
    def test_a_fail_completes_a_select_waiting_on_it(self, error: Exception) -> None:
        promise: Promise[int] = Promise()
        got: Chan[object] = Chan(1)
        thread = selecting(Recv(Chan(0)), Recv(promise), got=got)
        assert wait_until(lambda: waiting(promise) == 1, DUE)
        promise.fail(error)
        assert got.recv(DUE) == (1, promise)
        joined(thread)
        with pytest.raises(type(error)) as raised:
            promise.wait(0)
        assert raised.value is error
        assert getattr(error, "index", None) is None
        assert in_flight(promise) == 0

    def test_a_select_another_case_completed_leaves_the_promise_as_it_was(
        self,
    ) -> None:
        promise: Promise[int] = Promise()
        other: Chan[str] = Chan(0)
        got: Chan[object] = Chan(1)
        thread = selecting(Recv(promise), Recv(other), got=got)
        assert wait_until(lambda: waiting(promise) == 1, DUE)
        other.send("x", DUE)
        assert got.recv(DUE) == (1, "x")
        joined(thread)
        assert waiting(promise) == 0
        assert not promise.is_settled()
        promise.settle(42)
        assert promise.wait(0) == 42

    def test_a_stop_of_the_selecting_task_leaves_no_waiter(self, rt: Runtime) -> None:
        promise: Promise[int] = Promise()
        task = rt.spawn(lambda: select(Recv(promise), stop=this_task().stop))
        assert wait_until(lambda: waiting(promise) > 0 or not task.alive(), DUE)
        task.cancel()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert waiting(promise) == 0
        assert not promise.is_settled()

    @pytest.mark.asyncio
    async def test_an_awaited_select_gets_the_settled_promise(self) -> None:
        promise: Promise[int] = Promise()
        other: Chan[str] = Chan(0)
        selected = asyncio.ensure_future(aselect(Recv(other), Recv(promise)))
        await parked(promise)
        promise.settle(42)
        assert await asyncio.wait_for(selected, DUE) == (1, promise)
        assert promise.wait(0) == 42
        assert in_flight(promise) == 0

    @pytest.mark.asyncio
    async def test_an_awaited_select_cancelled_as_it_completes_gives_the_value_back(
        self,
    ) -> None:
        """Cancelled between the settle and its own next step."""
        promise: Promise[int] = Promise()
        selected = asyncio.ensure_future(aselect(Recv(promise)))
        await parked(promise)
        promise.settle(42)
        assert in_flight(promise) == 1  # handed over, not yet kept
        selected.cancel()
        with pytest.raises(asyncio.CancelledError):
            await selected
        assert in_flight(promise) == 0
        assert promise.wait(0) == 42

    @pytest.mark.asyncio
    async def test_an_awaited_select_timed_out_leaves_no_waiter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        advance = hold_clock(monkeypatch)
        promise: Promise[int] = Promise()
        selected = asyncio.ensure_future(aselect(Recv(promise), timeout=1.0))
        await parked(promise)
        advance(1.0)
        with pytest.raises(TimeoutError):
            await settled(selected, turns=10)
        assert waiting(promise) == 0

    def test_a_promise_is_not_a_send_case(self) -> None:
        with pytest.raises(TypeError, match="Recv"):
            Send(Promise(), 1)  # type: ignore[arg-type]

    def test_a_copy_in_another_process_is_refused(self, rt: Runtime) -> None:
        promise: Promise[int] = Promise()
        child = rt.spawn(selects_on, promise, target=Target.ISOLATED)
        assert "Promise from a process other than its home" in child.wait(DUE)


# -- across processes: module level, so a process imports them ---------------


def selects_on(promise: Promise[int]) -> str:
    """Why a select on *promise* is refused here."""
    try:
        Recv(promise)
    except TypeError as e:
        return str(e)
    return "accepted"


def settles(promise: Promise[Any], value: Any) -> None:
    """Settle *promise* with *value*."""
    promise.settle(value)


def fails_it(promise: Promise[Any]) -> None:
    """Fail *promise* with a ValueError."""
    promise.fail(ValueError("broken"))


def settles_unpicklable(promise: Promise[Any]) -> None:
    """Settle *promise* with a value that does not pickle."""
    promise.settle(lambda: None)


def _rebuilt_in(pid: int) -> OnlyHere:
    """Unpickle an OnlyHere: in the process it was made in, and nowhere else."""
    if os.getpid() != pid:
        raise ValueError(f"made in process {pid}, not here")
    return OnlyHere(pid)


class OnlyHere:
    """A value that pickles anywhere and unpickles only where it was made."""

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuilt_in, (self.pid,))


def settles_with_a_value_from_here(promise: Promise[Any]) -> None:
    """Settle *promise* with a value that unpickles only in this process."""
    promise.settle(OnlyHere(os.getpid()))


def makes_one(made: Chan[Promise[int]]) -> None:
    """Send a promise made here, unsettled, on *made*; then end."""
    made.send(Promise())


def waits(promise: Promise[int]) -> int:
    """The value of *promise*, waited for on a thread."""
    return promise.wait(DUE)


async def awaits(promise: Promise[int]) -> int:
    """The value of *promise*, awaited on the loop."""
    return await asyncio.wait_for(promise, DUE)


def settles_then_reads(promise: Promise[int], value: int) -> tuple[bool, int]:
    """Settle *promise* with *value*; then whether it is settled, and its value."""
    promise.settle(value)
    return promise.is_settled(), promise.wait(DUE)


def tells_whether_settled(promise: Promise[int]) -> bool:
    """is_settled(), asked from a thread."""
    return promise.is_settled()


def settles_what_it_receives(promises: Chan[Promise[int]]) -> None:
    """Settle the promise sent on *promises* with 42."""
    promises.recv(DUE).settle(42)


class TestAcrossProcesses:
    def test_a_process_task_settles_it(self, rt: Runtime) -> None:
        promise: Promise[dict[str, int]] = Promise()
        rt.spawn(settles, promise, {"n": 1}, target=Target.ISOLATED)
        assert promise.wait(DUE) == {"n": 1}

    def test_a_process_task_fails_it(self, rt: Runtime) -> None:
        promise: Promise[int] = Promise()
        rt.spawn(fails_it, promise, target=Target.ISOLATED)
        with pytest.raises(ValueError, match="broken"):
            promise.wait(DUE)

    def test_a_scheduler_job_settles_it(self, rt: Runtime) -> None:
        promise: Promise[int] = Promise()
        Scheduler(rt, SchedulerPolicy(max_workers=1)).spawn(settles, promise, 42)
        assert promise.wait(DUE) == 42

    @pytest.mark.parametrize("reads", [waits, awaits])
    def test_a_process_task_waits_for_it(self, rt: Runtime, reads: Any) -> None:
        promise: Promise[int] = Promise()
        child = rt.spawn(reads, promise, target=Target.ISOLATED)
        promise.settle(42)
        assert child.wait(DUE) == 42

    def test_every_process_waiting_gets_the_value(self, rt: Runtime) -> None:
        promise: Promise[int] = Promise()
        children = [rt.spawn(waits, promise, target=Target.ISOLATED) for _ in range(2)]
        children.append(rt.spawn(awaits, promise, target=Target.ISOLATED))
        promise.settle(42)
        assert [child.wait(DUE) for child in children] == [42, 42, 42]
        assert promise.wait(0) == 42  # still there, after three reads from afar
        # Each child confirms its read over the link, or its link's end does
        assert wait_until(lambda: in_flight(promise) == 0, DUE)

    def test_one_process_settles_it_for_another(self, rt: Runtime) -> None:
        promise: Promise[int] = Promise()
        reader = rt.spawn(waits, promise, target=Target.ISOLATED)
        rt.spawn(settles, promise, 42, target=Target.ISOLATED)
        assert reader.wait(DUE) == 42

    def test_a_second_settle_from_a_process_is_ignored(self, rt: Runtime) -> None:
        """The child's own value is dropped where the promise was made: the
        child reads the first one too."""
        promise: Promise[int] = Promise()
        promise.settle(1)
        child = rt.spawn(settles_then_reads, promise, 2, target=Target.ISOLATED)
        assert child.wait(DUE) == (True, 1)
        assert promise.wait(0) == 1

    def test_a_process_asks_whether_it_is_settled(self, rt: Runtime) -> None:
        promise: Promise[int] = Promise()
        assert (
            rt.spawn(tells_whether_settled, promise, target=Target.ISOLATED).wait(DUE)
            is False
        )
        promise.settle(1)
        assert (
            rt.spawn(tells_whether_settled, promise, target=Target.ISOLATED).wait(DUE)
            is True
        )

    def test_a_value_that_does_not_pickle_settles_it_with_why(
        self, rt: Runtime
    ) -> None:
        promise: Promise[Any] = Promise()
        rt.spawn(settles_unpicklable, promise, target=Target.ISOLATED)
        with pytest.raises(RuntimeError, match="could not be settled"):
            promise.wait(DUE)

    def test_a_value_that_does_not_pickle_fails_the_read_from_a_process(
        self, rt: Runtime
    ) -> None:
        """Settled here with a value that cannot cross: a read from another
        process raises, and one here still gives the value."""
        promise: Promise[Any] = Promise()
        value = lambda: None  # noqa: E731
        promise.settle(value)
        child = rt.spawn(waits, promise, target=Target.ISOLATED)
        with pytest.raises(Exception, match="pickle"):
            child.wait(DUE)
        assert promise.wait(0) is value

    def test_a_value_that_does_not_unpickle_here_settles_it_with_why(
        self, rt: Runtime
    ) -> None:
        """It pickled in the child and fails to unpickle where the promise
        lives: settled with that, so no wait is left for a value that never comes."""
        promise: Promise[Any] = Promise()
        rt.spawn(settles_with_a_value_from_here, promise, target=Target.ISOLATED)
        with pytest.raises(
            RuntimeError, match="could not be settled.*not here"
        ) as raised:
            promise.wait(DUE)
        # The unpickling error itself, raised in this process: kept as the cause
        assert isinstance(raised.value.__cause__, ValueError)

    def test_a_promise_whose_process_ended_raises_and_does_not_hang(
        self, rt: Runtime
    ) -> None:
        """Made in a child that then ended: nothing can settle it any more. A
        read says so, and a settle is dropped."""
        made: Chan[Promise[int]] = Chan(None)
        child = rt.spawn(makes_one, made, target=Target.ISOLATED)
        promise = made.recv(DUE)
        child.wait(DUE)
        promise.settle(1)
        with pytest.raises(ChanClosedError):
            promise.wait(DUE)
        with pytest.raises(ChanClosedError):
            promise.is_settled()

    def test_it_crosses_inside_a_value_sent_on_a_chan(self, rt: Runtime) -> None:
        promises: Chan[Promise[int]] = Chan(None)
        rt.spawn(settles_what_it_receives, promises, target=Target.ISOLATED)
        promise: Promise[int] = Promise()
        promises.send(promise)
        assert promise.wait(DUE) == 42


# -- Task._on_end() -----------------------------------------------------------


def returns(value: int) -> int:
    """Return *value*."""
    return value


def fails(*_: object) -> None:
    """Raise a ValueError, whatever it is called with."""
    raise ValueError("broken")


def exits(*_: object) -> None:
    """Raise SystemExit, which is not an Exception."""
    raise SystemExit("from on_end")


def until_stopped(running: Chan[None]) -> None:
    """Report running, then wait on a channel nothing sends to: its stop ends
    the wait, and the function, with StoppedError."""
    running.send(None)
    Chan[None](0).recv(stop=this_task().stop)


async def areturns(value: int) -> int:
    """Return *value*, on the loop."""
    return value


def returns_once_stopped(running: Chan[None]) -> int:
    """Report running, wait for the stop, then return a value."""
    running.send(None)
    this_task().stop.wait()
    return 42


def outcome_of(task: Task) -> Promise[int]:
    """A Promise settled from *task*'s end, with its result or its error."""
    promise: Promise[int] = Promise()

    def settle(end: TaskDone) -> None:
        if end.error is not None:
            promise.fail(end.error)
        else:
            promise.settle(end.result)

    task._on_end(settle)
    return promise


class TestTaskOnEnd:
    def test_it_settles_a_promise_with_a_thread_tasks_result(self, rt: Runtime) -> None:
        assert outcome_of(rt.spawn(returns, 42)).wait(DUE) == 42

    def test_it_settles_a_promise_with_a_loop_tasks_result(self, rt: Runtime) -> None:
        assert outcome_of(rt.spawn(areturns, 42)).wait(DUE) == 42

    def test_it_settles_a_promise_with_a_scheduler_jobs_result(
        self, rt: Runtime
    ) -> None:
        scheduler = Scheduler(rt, SchedulerPolicy(max_workers=1))
        assert outcome_of(scheduler.spawn(returns, 42)).wait(DUE) == 42

    def test_it_settles_a_promise_with_a_process_tasks_result(
        self, rt: Runtime
    ) -> None:
        task = rt.spawn(returns, 42, target=Target.ISOLATED)
        assert outcome_of(task).wait(DUE) == 42

    def test_it_settles_a_promise_with_the_tasks_error(self, rt: Runtime) -> None:
        with pytest.raises(ValueError, match="broken"):
            outcome_of(rt.spawn(fails)).wait(DUE)

    def test_a_cancelled_task_settles_it_with_the_stop(self, rt: Runtime) -> None:
        running: Chan[None] = Chan(None)
        task = rt.spawn(until_stopped, running)
        ended = outcome_of(task)
        running.recv(DUE)
        assert not ended.is_settled()
        task.cancel()
        with pytest.raises(StoppedError):
            ended.wait(DUE)

    @pytest.mark.parametrize("on", ["runtime", "scheduler"])
    def test_a_cancelled_task_that_returns_settles_it_with_what_it_returned(
        self, rt: Runtime, on: str
    ) -> None:
        """Its end is the function's, not the cancel's: no StoppedError in
        place of the value, and none before the function has returned."""
        running: Chan[None] = Chan(None)
        spawner = (
            rt if on == "runtime" else Scheduler(rt, SchedulerPolicy(max_workers=1))
        )
        task = spawner.spawn(returns_once_stopped, running)
        ended = outcome_of(task)
        running.recv(DUE)
        assert not ended.is_settled()
        task.cancel()
        assert ended.wait(DUE) == 42

    def test_on_an_ended_task_it_calls_at_once(self, rt: Runtime) -> None:
        task = rt.spawn(returns, 42)
        assert task.join(DUE)
        assert outcome_of(task).wait(0) == 42

    def test_on_an_ended_task_a_function_that_raises_is_not_the_callers_error(
        self, rt: Runtime
    ) -> None:
        """Logged, as one called at the task's end is: _on_end() never raises it."""
        task = rt.spawn(returns, 42)
        assert task.join(DUE)
        task._on_end(fails)
        assert outcome_of(task).wait(0) == 42

    def test_on_an_ended_task_an_interrupt_reaches_a_caller_on_the_main_thread(
        self, rt: Runtime
    ) -> None:
        """What is not an Exception is the caller's to see there: a Ctrl-C
        landing in the function is not swallowed."""
        assert threading.current_thread() is threading.main_thread()
        task = rt.spawn(returns, 42)
        assert task.join(DUE)
        with pytest.raises(SystemExit, match="from on_end"):
            task._on_end(exits)

    def test_an_unregistered_function_is_not_called(self, rt: Runtime) -> None:
        running: Chan[None] = Chan(None)
        task = rt.spawn(until_stopped, running)
        calls: list[str] = []
        unregister = task._on_end(lambda end: calls.append("dropped"))
        ended = outcome_of(task)
        unregister()
        running.recv(DUE)
        task.cancel()
        with pytest.raises(StoppedError):
            ended.wait(DUE)
        assert calls == []

    @pytest.mark.parametrize("raises", [fails, exits])
    def test_a_function_that_raises_does_not_keep_the_next_from_running(
        self, rt: Runtime, raises: Any
    ) -> None:
        """Whatever it raises, an Exception or not: what is told of the end
        after it still is."""
        running: Chan[None] = Chan(None)
        task = rt.spawn(until_stopped, running)
        task._on_end(raises)
        ended = outcome_of(task)
        running.recv(DUE)
        task.cancel()
        with pytest.raises(StoppedError):
            ended.wait(DUE)
