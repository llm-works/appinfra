# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""this_task().call(): a callable of either kind, called as part of the task
that awaits it."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Runtime,
    StoppedError,
    StopSignal,
    Target,
    Task,
    sync_lane,
    this_task,
    uninterrupted,
)
from appinfra.runtime.core import calls
from tests.helpers.runtime import local_config

DUE = 30.0


# Module level: an ISOLATED task's call is pickled
def _on_main_thread(barrier: threading.Barrier | None = None) -> bool:
    if barrier is not None:
        barrier.wait(DUE)  # both calls at once, or broken at the deadline
    return threading.current_thread() is threading.main_thread()


async def _calls_on_main() -> bool:
    me = this_task()
    first = await me.call(_on_main_thread)
    return first and await me.call(_on_main_thread)


async def _spawned_calls_elsewhere() -> tuple[bool, bool]:
    other = this_task().spawn(_calls_on_main, target=Target.LOCAL)
    return await this_task().call(_on_main_thread), await other


async def _concurrent_calls() -> list[bool]:
    barrier = threading.Barrier(2)
    call = this_task().call
    return sorted(
        await asyncio.gather(
            call(_on_main_thread, barrier), call(_on_main_thread, barrier)
        )
    )


def _runtime(**config: Any) -> Iterator[Runtime]:
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(**config),
    )
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime."""
    yield from _runtime()


@pytest.fixture
def rt_quick_kill() -> Iterator[Runtime]:
    """A runtime that declares a task lost as soon as its kill finds it running."""
    yield from _runtime(kill_timeout=0)


def test_an_async_function_is_awaited_in_the_calling_task(rt: Runtime) -> None:
    async def inner() -> asyncio.Task[Any] | None:
        return asyncio.current_task()

    async def outer() -> bool:
        return await this_task().call(inner) is asyncio.current_task()

    assert rt.spawn(outer).wait(DUE) is True


def test_a_sync_function_runs_on_a_thread_as_the_calling_task(rt: Runtime) -> None:
    def inner(x: int) -> tuple[int, int, Any, Any]:
        me = this_task()
        return x, threading.get_ident(), me.id, me.stop

    async def outer() -> bool:
        me = this_task()
        x, ident, task_id, stop = await me.call(inner, 7)
        return (
            x == 7
            and ident != threading.get_ident()
            and task_id == me.id
            and stop is me.stop
        )

    assert rt.spawn(outer).wait(DUE) is True


def test_an_idle_call_thread_takes_the_next_call(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # None idle but the first call's: other tests leave idle threads behind
    monkeypatch.setattr(calls, "_threads", calls._Threads(DUE))

    async def outer() -> bool:
        me = this_task()
        first = await me.call(threading.get_ident)
        return first == await me.call(threading.get_ident)

    assert rt.spawn(outer).wait(DUE) is True


def test_a_sync_error_is_raised_in_the_caller(rt: Runtime) -> None:
    def fails() -> None:
        raise ValueError("boom")

    async def outer() -> None:
        await this_task().call(fails)

    with pytest.raises(ValueError, match="boom"):
        rt.spawn(outer).wait(DUE)


def test_a_cancel_waits_for_the_sync_function_and_lands_at_the_next_await(
    rt: Runtime,
) -> None:
    """The function sees the stop and returns; the call returns its value,
    and the cancel is raised at the next await: the task ends stopped."""
    entered = threading.Event()
    seen: list[str] = []

    def inner() -> str:
        entered.set()
        assert this_task().stop.wait(DUE)
        return "value"

    async def outer() -> None:
        seen.append(await this_task().call(inner))
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            seen.append("cancelled at the next await")
            raise
        seen.append("not cancelled")

    task = rt.spawn(outer)
    assert entered.wait(DUE)
    task.cancel()
    with pytest.raises(StoppedError):
        task.wait(DUE)
    assert seen == ["value", "cancelled at the next await"]


def test_a_cancel_not_a_stop_is_raised_by_the_call_once_it_ends(rt: Runtime) -> None:
    """One cancel during the call, of the task's own asyncio code: the
    function runs to its end, then the call raises it, its count kept."""

    async def outer() -> tuple[list[str], int]:
        task = asyncio.current_task()
        assert task is not None
        loop = asyncio.get_running_loop()
        released = threading.Event()
        seen: list[str] = []

        def inner() -> None:
            # In this order on the loop: the cancel lands in the call's wait
            loop.call_soon_threadsafe(task.cancel)
            loop.call_soon_threadsafe(released.set)
            assert released.wait(DUE)
            seen.append("ended")

        try:
            await this_task().call(inner)
        except asyncio.CancelledError:
            seen.append("raised by the call")
            count = task.cancelling()
            task.uncancel()
            return seen, count
        return seen, task.cancelling()

    assert rt.spawn(outer).wait(DUE) == (["ended", "raised by the call"], 1)


def test_a_call_s_error_under_a_cancel_raised_by_it_is_read(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel is raised and the function's error dropped, read all the
    same: asyncio does not report it as never retrieved."""
    outcomes: list[asyncio.Future[Any]] = []
    handed = calls._handed

    def kept(*args: Any) -> asyncio.Future[Any]:
        outcomes.append(handed(*args))
        return outcomes[-1]

    monkeypatch.setattr(calls, "_handed", kept)

    async def outer() -> bool:
        task = asyncio.current_task()
        assert task is not None
        loop = asyncio.get_running_loop()
        released = threading.Event()

        def inner() -> None:
            loop.call_soon_threadsafe(task.cancel)
            loop.call_soon_threadsafe(released.set)
            assert released.wait(DUE)
            raise ValueError("dropped")

        with contextlib.suppress(asyncio.CancelledError):
            await this_task().call(inner)
        task.uncancel()
        # Private: asyncio's own flag, reported when the future is collected
        return bool(outcomes[0]._log_traceback)  # type: ignore[attr-defined]

    assert rt.spawn(outer).wait(DUE) is False


def test_a_timeout_around_a_sync_call_raises_timeout_error(rt: Runtime) -> None:
    """The timeout's cancel waits for the function, then is the call's own
    raise: asyncio.timeout() turns it into TimeoutError, with none left over."""

    async def outer() -> str:
        loop = asyncio.get_running_loop()
        released = threading.Event()
        try:
            async with asyncio.timeout(None) as timeout:

                def expire() -> None:
                    timeout.reschedule(loop.time())  # its cancel, queued now
                    loop.call_soon(released.set)  # after it

                def inner() -> str:
                    loop.call_soon_threadsafe(expire)
                    assert released.wait(DUE)
                    return "value"

                await this_task().call(inner)
        except TimeoutError:
            await asyncio.sleep(0)  # no cancel left for the next await
            return "timed out"
        return "not timed out"

    assert rt.spawn(outer).wait(DUE) == "timed out"


def test_a_timeout_before_a_stop_with_no_cancel_is_raised_by_the_call(
    rt: Runtime,
) -> None:
    """An @uninterrupted task's stop comes with no cancel of its own: the
    timeout's cancel, landed before it, is still raised by the call."""
    handles: list[Task] = []
    spawned = threading.Event()

    @uninterrupted
    async def outer() -> list[str]:
        loop = asyncio.get_running_loop()
        landed = threading.Event()
        seen: list[str] = []
        try:
            async with asyncio.timeout(None) as timeout:

                def expire() -> None:
                    timeout.reschedule(loop.time())  # its _on_timeout, queued now
                    # A hop after _on_timeout, which queues the task's wakeup:
                    # landed is set once the task has seen the cancel
                    loop.call_soon(loop.call_soon, landed.set)

                def inner() -> None:
                    loop.call_soon_threadsafe(expire)
                    assert landed.wait(DUE) and spawned.wait(DUE)
                    handles[0].cancel()  # sets the stop alone

                await this_task().call(inner)
                seen.append("returned")
                await asyncio.sleep(0)
        except TimeoutError:
            seen.append("timed out")
        return seen

    handles.append(rt.spawn(outer))
    spawned.set()
    assert handles[0].wait(DUE) == ["timed out"]


def test_a_timeout_then_a_stop_in_one_call_is_raised_by_the_call(rt: Runtime) -> None:
    """Both kinds of cancel reach the call: the timeout's is raised by the
    call, not after its value; the stop's leaves the task stopped."""
    handles: list[Task] = []
    spawned = threading.Event()
    seen: list[str] = []

    async def outer() -> None:
        loop = asyncio.get_running_loop()
        landed = threading.Event()
        try:
            async with asyncio.timeout(None) as timeout:

                def expire() -> None:
                    timeout.reschedule(loop.time())  # its _on_timeout, queued now
                    # A hop after the task's wakeup, as in the test above
                    loop.call_soon(loop.call_soon, landed.set)

                def inner() -> None:
                    loop.call_soon_threadsafe(expire)
                    assert landed.wait(DUE) and spawned.wait(DUE)
                    # Its cancel, queued before this call's outcome
                    handles[0].cancel()

                await this_task().call(inner)
                seen.append("returned")
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            seen.append("cancelled")
            raise

    handles.append(rt.spawn(outer))
    spawned.set()
    with pytest.raises(StoppedError):
        handles[0].wait(DUE)
    assert seen == ["cancelled"]


def test_a_kill_loses_the_task_while_its_sync_call_runs(
    rt_quick_kill: Runtime,
) -> None:
    entered, release = threading.Event(), threading.Event()

    def deaf() -> None:
        entered.set()
        release.wait()

    async def outer() -> None:
        await this_task().call(deaf)

    task = rt_quick_kill.spawn(outer)
    assert entered.wait(DUE)
    try:
        task.kill()
        assert task.join(DUE)
        assert task.lost
    finally:
        release.set()


def test_a_lost_sync_call_does_not_hold_the_loop_through_shutdown(
    rt_quick_kill: Runtime,
) -> None:
    """Its task lost, the loop's closing ends the wait: the loop closes."""
    rt = rt_quick_kill
    entered, release = threading.Event(), threading.Event()

    def deaf() -> None:
        entered.set()
        release.wait()

    async def outer() -> None:
        await this_task().call(deaf)

    try:
        task = rt.spawn(outer)
        assert entered.wait(DUE)
        task.kill()
        assert task.join(DUE) and task.lost
        rt.shutdown(timeout=DUE)
        assert rt._host._thread is None  # joined: the loop ended and closed
    finally:
        release.set()


def test_a_closing_loop_ends_a_wait_another_cancel_reached_first() -> None:
    """Two cancels before the task wakes: asyncio raises the first, without
    the closing one's message. The wait still ends at once."""

    async def main() -> bool:
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        task = asyncio.ensure_future(calls._to_end(lambda: done, StopSignal()))
        await asyncio.sleep(0)  # parked in the wait
        task.cancel()  # a kill's
        calls.close(asyncio.get_running_loop())  # as LoopHost does, closing
        task.cancel(calls.CLOSING)
        try:
            await asyncio.sleep(0)  # the task's step: it raises, or waits again
            return task.done()
        finally:
            done.set_result(None)  # a task waiting again ends with the call
            with contextlib.suppress(asyncio.CancelledError):
                await task

    assert asyncio.run(main()) is True


def test_a_call_s_error_after_a_closing_loop_ended_its_wait_is_read() -> None:
    """The wait ends before the call: the error that ends it later is read
    all the same, and asyncio does not report it as never retrieved."""

    async def main() -> bool:
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        task = asyncio.ensure_future(calls._to_end(lambda: done, StopSignal()))
        await asyncio.sleep(0)  # parked in the wait
        calls.close(asyncio.get_running_loop())
        task.cancel(calls.CLOSING)
        with contextlib.suppress(asyncio.CancelledError):
            await task
        done.set_exception(ValueError("after the wait"))
        await asyncio.sleep(0)  # its done callbacks run
        # Private: asyncio's own flag, reported when the future is collected
        return bool(done._log_traceback)  # type: ignore[attr-defined]

    assert asyncio.run(main()) is False


def test_a_cancel_asked_for_before_the_call_is_not_lost_in_it(rt: Runtime) -> None:
    """Delivered at the call's first await, it is raised once the call ends."""

    async def outer() -> tuple[str, int]:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        try:
            await this_task().call(str, "value")
        except asyncio.CancelledError:
            count = task.cancelling()
            task.uncancel()
            return "raised by the call", count
        return "not raised", task.cancelling()

    assert rt.spawn(outer).wait(DUE) == ("raised by the call", 1)


@pytest.mark.parametrize("marked", [False, True], ids=["argument", "mark"])
def test_uninterrupted_runs_an_async_function_through_a_cancel(
    rt: Runtime, marked: bool
) -> None:
    """uninterrupted=True, or the function's @uninterrupted mark alone."""
    entered = threading.Event()
    seen: list[str] = []

    async def inner() -> None:
        entered.set()
        assert await this_task().stop.stopped(DUE)
        await asyncio.sleep(0)  # an await after the stop: not interrupted
        seen.append("ended")

    if marked:
        uninterrupted(inner)

    async def outer() -> None:
        await this_task().call(inner, uninterrupted=not marked)
        seen.append("returned")
        await asyncio.sleep(0)
        seen.append("not cancelled")

    task = rt.spawn(outer)
    assert entered.wait(DUE)
    task.cancel()
    with pytest.raises(StoppedError):
        task.wait(DUE)
    assert seen == ["ended", "returned"]


def test_an_async_generator_function_is_refused(rt: Runtime) -> None:
    async def gen() -> AsyncIterator[int]:
        yield 1

    async def outer() -> None:
        await this_task().call(gen)

    with pytest.raises(TypeError, match="async generator"):
        rt.spawn(outer).wait(DUE)


def test_a_sync_lane_task_keeps_one_thread_for_its_calls(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between its calls, another task's call takes no thread from it."""
    monkeypatch.setattr(calls, "_threads", calls._Threads(DUE))  # none idle
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        holding.set()
        assert release.wait(DUE)

    async def other() -> None:
        await this_task().call(hold)  # on a thread no task holds

    @sync_lane
    async def outer() -> bool:
        me = this_task()
        first = await me.call(threading.get_ident)
        peer = me.spawn(other)
        try:
            assert await asyncio.to_thread(holding.wait, DUE)
            return first == await me.call(threading.get_ident)
        finally:
            release.set()
            await peer

    assert rt.spawn(outer).wait(DUE) is True


class _NoThreads:
    def submit(self, work: calls.Work) -> None:
        raise RuntimeError("can't start new thread")


def test_a_sync_lane_task_with_no_thread_to_hold_fails(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calls, "_threads", _NoThreads())

    @sync_lane
    async def outer() -> None:
        pass

    with pytest.raises(RuntimeError, match="can't start new thread"):
        rt.spawn(outer).wait(DUE)


class TestInAProcessOfItsOwn:
    def test_its_sync_calls_run_on_the_main_thread(self, rt: Runtime) -> None:
        assert rt.spawn(_calls_on_main, target=Target.ISOLATED).wait(DUE) is True

    def test_a_task_it_spawns_does_not_get_the_main_thread(self, rt: Runtime) -> None:
        task = rt.spawn(_spawned_calls_elsewhere, target=Target.ISOLATED)
        assert task.wait(DUE) == (True, False)

    def test_a_call_while_the_main_thread_is_busy_runs_elsewhere(
        self, rt: Runtime
    ) -> None:
        task = rt.spawn(_concurrent_calls, target=Target.ISOLATED)
        assert task.wait(DUE) == [False, True]
