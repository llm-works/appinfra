# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: long-lived workers running submitted jobs from a shared queue. A
job's handle gives its result, and cancels it queued or running; the queue's
capacity is the backpressure."""

from __future__ import annotations

import contextlib
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.runtime import (
    Pool,
    Runtime,
    StoppedError,
    StopToken,
    Task,
    TaskContext,
    this_task,
)
from tests.helpers.lg import quiet_lg

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0
# Rounds a race test runs, each trying the interleaving anew
ROUNDS = 200


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(quiet_lg())
    runtime.start()
    yield runtime
    runtime.stop()


@pytest.fixture
def pool(rt: Runtime) -> Iterator[Pool]:
    p = Pool(rt, workers=2, queue=4)
    yield p
    p.stop()
    p.wait(timeout=DUE)


def double(n: int) -> int:
    return n * 2


def fails() -> None:
    raise ValueError("boom")


def until_stopped() -> bool:
    """Wait on the job's token; True once it was stopped."""
    return this_task().token.wait(DUE)


def stopped_context(rt: Runtime) -> TaskContext:
    """this_task() of a task that was cancelled: what it spawns starts with
    its token stopped, so the runtime skips the call."""
    held: list[TaskContext] = []
    got = threading.Event()

    def hold() -> None:
        held.append(this_task())
        got.set()
        this_task().token.wait(DUE)

    task = rt.spawn(hold)
    assert got.wait(DUE)
    task.cancel()
    with contextlib.suppress(StoppedError):
        task.wait(timeout=DUE)
    return held[0]


class RefusingWorkers:
    """A spawner that starts *allowed* of a pool's workers on *rt*, then
    refuses the rest, as a runtime out of threads would."""

    def __init__(self, rt: Runtime, allowed: int = 0) -> None:
        self._rt = rt
        self._allowed = allowed

    def spawn(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Task:
        if getattr(fn, "__name__", "") == "_work":
            if self._allowed == 0:
                raise ValueError("refused")
            self._allowed -= 1
        return self._rt.spawn(fn, *args, **kwargs)


class HeldWorkers:
    """A spawner on *context* that holds each pool worker until *go* is
    set, says when one is held, and sets *done* when one ends."""

    def __init__(self, context: TaskContext) -> None:
        self._context = context
        self.held = threading.Event()
        self.go = threading.Event()
        self.done = threading.Event()

    def spawn(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Task:
        if getattr(fn, "__name__", "") == "_work":
            work = fn

            def held(*inner: Any) -> Any:
                self.held.set()
                self.go.wait(DUE)
                try:
                    return work(*inner)
                finally:
                    self.done.set()

            fn = held
        return self._context.spawn(fn, *args, **kwargs)


class Blocker:
    """A job that says it started, then waits to be released."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self) -> str:
        self.started.set()
        assert self.release.wait(DUE)
        return "released"


class TestJobs:
    def test_a_job_gives_its_result(self, pool: Pool) -> None:
        job = pool.submit(double, 21)
        assert job.result(timeout=DUE) == 42
        assert job.done()

    def test_the_result_can_be_asked_again(self, pool: Pool) -> None:
        job = pool.submit(double, 4)
        assert job.result(timeout=DUE) == 8
        assert job.result(timeout=0) == 8

    def test_a_failing_job_raises_and_the_pool_goes_on(self, pool: Pool) -> None:
        with pytest.raises(ValueError, match="boom"):
            pool.submit(fails).result(timeout=DUE)
        assert pool.submit(double, 1).result(timeout=DUE) == 2

    def test_a_job_ending_in_systemexit_raises_it_and_the_pool_goes_on(
        self, pool: Pool
    ) -> None:
        """An error beyond Exception ends the job, as it ends a task: it is
        the job's outcome, and the worker goes on."""
        with pytest.raises(SystemExit):
            pool.submit(sys.exit, 3).result(timeout=DUE)
        assert pool.submit(double, 1).result(timeout=DUE) == 2

    def test_the_workers_take_the_pool_name(self, rt: Runtime) -> None:
        pool = Pool(rt, workers=1, name="fetchers")
        try:
            # A job runs as its worker: this_task() names the worker
            job = pool.submit(lambda: this_task().name)
            assert job.result(timeout=DUE) == "fetchers"
        finally:
            pool.stop()
            pool.wait(timeout=DUE)

    def test_a_job_runs_as_its_worker_with_a_token_of_its_own(
        self, rt: Runtime
    ) -> None:
        """this_task() in a job is its worker's: same id, and it spawns on
        the worker's runtime; only the token is the job's."""

        def identity() -> tuple[int, StopToken, int]:
            task = this_task()
            return task.id, task.token, task.spawn(double, 2).wait(timeout=DUE)

        pool = Pool(rt, workers=1)
        try:
            first = pool.submit(identity).result(timeout=DUE)
            second = pool.submit(identity).result(timeout=DUE)
        finally:
            pool.stop()
            pool.wait(timeout=DUE)
        assert first[0] == second[0]
        assert first[1] is not second[1]
        assert first[2] == second[2] == 4

    def test_jobs_run_on_the_workers_not_a_thread_each(self, pool: Pool) -> None:
        jobs = [pool.submit(threading.get_ident) for _ in range(50)]
        threads = {job.result(timeout=DUE) for job in jobs}
        assert len(threads) <= 2

    def test_result_times_out_while_the_job_runs(self, pool: Pool) -> None:
        blocker = Blocker()
        job = pool.submit(blocker)
        try:
            with pytest.raises(TimeoutError):
                job.result(timeout=0)
            assert not job.done()
        finally:
            blocker.release.set()
        assert job.result(timeout=DUE) == "released"


class TestQueue:
    def test_a_full_queue_refuses_try_submit(self, rt: Runtime) -> None:
        pool = Pool(rt, workers=1, queue=1)
        blocker = Blocker()
        try:
            running = pool.submit(blocker)
            assert blocker.started.wait(DUE)
            queued = pool.try_submit(double, 1)
            assert queued is not None
            assert pool.try_submit(double, 2) is None
            blocker.release.set()
            assert running.result(timeout=DUE) == "released"
            assert queued.result(timeout=DUE) == 2
        finally:
            blocker.release.set()
            pool.stop()
            pool.wait(timeout=DUE)


class TestCancel:
    def test_a_queued_job_cancelled_never_runs(self, rt: Runtime) -> None:
        pool = Pool(rt, workers=1, queue=2)
        blocker = Blocker()
        ran = threading.Event()
        try:
            pool.submit(blocker)
            assert blocker.started.wait(DUE)
            queued = pool.submit(ran.set)
            queued.cancel()
            blocker.release.set()
            # It ends as the worker reaches it, which ends it instead of running it
            with pytest.raises(StoppedError):
                queued.result(timeout=DUE)
            assert queued.done()
            # A later job runs after it
            assert pool.submit(double, 3).result(timeout=DUE) == 6
            assert not ran.is_set()
        finally:
            blocker.release.set()
            pool.stop()
            pool.wait(timeout=DUE)

    def test_a_running_job_cancelled_sees_its_token_stop(self, pool: Pool) -> None:
        started = threading.Event()

        def until_cancelled() -> bool:
            started.set()
            return until_stopped()

        job = pool.submit(until_cancelled)
        assert started.wait(DUE)
        job.cancel()
        assert job.result(timeout=DUE) is True
        # Only the job's token was stopped: its worker runs the next one
        assert pool.submit(double, 5).result(timeout=DUE) == 10

    def test_cancels_racing_the_workers_leave_the_pool_working(
        self, rt: Runtime
    ) -> None:
        """A job cancelled as a worker takes it either ran or ended with
        StoppedError; the worker lives on either way."""
        # Room for every round: no submit waits on a worker that has died
        pool = Pool(rt, workers=2, queue=ROUNDS + 1)
        try:
            for n in range(ROUNDS):
                job = pool.submit(double, n)
                job.cancel()
                with contextlib.suppress(StoppedError):
                    assert job.result(timeout=DUE) == n * 2
            assert pool.submit(double, 1).result(timeout=DUE) == 2
        finally:
            pool.stop()
            pool.wait(timeout=DUE)


class TestLifecycle:
    def test_a_pool_whose_workers_cannot_start_raises(self, rt: Runtime) -> None:
        """No pool exists without its workers: one taking jobs no worker
        runs would hang every submit() and result()."""
        with pytest.raises(ValueError, match="refused"):
            Pool(RefusingWorkers(rt), workers=2, queue=4)

    def test_a_pool_on_a_stopped_spawner_raises(self, rt: Runtime) -> None:
        """On a spawner already stopped, no worker runs: Pool() raises
        StoppedError instead of waiting for them."""
        context = stopped_context(rt)
        raised: list[BaseException] = []

        def make() -> None:
            try:
                Pool(context, workers=2)
            except BaseException as e:
                raised.append(e)

        # A daemon: a Pool() that never returns must not hold the process
        thread = threading.Thread(target=make, daemon=True)
        thread.start()
        thread.join(DUE)
        assert [type(e) for e in raised] == [StoppedError]

    def test_a_pool_interrupted_at_start_ends_its_workers(self, rt: Runtime) -> None:
        """Pool() stopped while it waits for its workers, which another
        task's context spawned: it stops the pool before it raises, so the
        workers end instead of waiting on the queue for good."""
        contexts: list[TaskContext] = []
        got = threading.Event()
        let_go = threading.Event()

        def hold() -> None:
            contexts.append(this_task())
            got.set()
            let_go.wait()  # alive until the end of the test, below

        holder = rt.spawn(hold)
        spawner: HeldWorkers | None = None
        try:
            assert got.wait(DUE)
            spawner = HeldWorkers(contexts[0])
            raised: list[BaseException] = []

            def make() -> None:
                try:
                    Pool(spawner, workers=1)
                except BaseException as e:
                    raised.append(e)

            maker = rt.spawn(make)
            assert spawner.held.wait(DUE)  # Pool() now waits for it
            maker.cancel()
            with contextlib.suppress(StoppedError):
                maker.wait(timeout=DUE)
            assert [type(e) for e in raised] == [StoppedError]
            spawner.go.set()
            assert spawner.done.wait(DUE)
        finally:
            if spawner is not None:
                spawner.go.set()
            let_go.set()
            holder.cancel()

    def test_a_worker_that_cannot_start_ends_those_that_did(self, rt: Runtime) -> None:
        """Pool() raises once the workers that did start have ended."""
        with pytest.raises(ValueError, match="refused"):
            Pool(RefusingWorkers(rt, allowed=1), workers=2, queue=4)

    def test_close_lets_the_workers_drain_the_queue(self, rt: Runtime) -> None:
        pool = Pool(rt, workers=1, queue=8)
        jobs = [pool.submit(double, n) for n in range(8)]
        pool.close()
        pool.wait(timeout=DUE)
        assert [job.result(timeout=0) for job in jobs] == [n * 2 for n in range(8)]

    def test_a_closed_pool_refuses_jobs(self, rt: Runtime) -> None:
        pool = Pool(rt, workers=1)
        pool.close()
        pool.wait(timeout=DUE)
        with pytest.raises(RuntimeError, match="closed"):
            pool.submit(double, 1)
        with pytest.raises(RuntimeError, match="closed"):
            pool.try_submit(double, 1)

    def test_stop_cancels_the_queued_jobs_and_stops_the_running(
        self, rt: Runtime
    ) -> None:
        pool = Pool(rt, workers=1, queue=2)
        started = threading.Event()

        def until_cancelled() -> bool:
            started.set()
            return until_stopped()

        running = pool.submit(until_cancelled)
        assert started.wait(DUE)
        queued = pool.submit(double, 1)
        pool.stop()
        pool.wait(timeout=DUE)
        assert running.result(timeout=0) is True
        with pytest.raises(StoppedError):
            queued.result(timeout=0)

    def test_workers_below_one_or_a_negative_queue_are_refused(
        self, rt: Runtime
    ) -> None:
        with pytest.raises(ValueError, match="workers"):
            Pool(rt, workers=0)
        with pytest.raises(ValueError, match="queue"):
            Pool(rt, workers=1, queue=-1)
