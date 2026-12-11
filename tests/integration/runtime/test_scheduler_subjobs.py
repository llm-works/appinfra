# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler job's spawn with the GLOBAL or ISOLATED target: the sub-job is
a job of the same Scheduler, placed on a worker."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    Group,
    Runtime,
    Scheduler,
    SchedulerLane,
    SchedulerPolicy,
    StoppedError,
    Target,
    TaskKind,
    TaskLostError,
    this_task,
)
from tests.helpers.wait import wait_until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each worker."""
    runtime = Runtime(LoggerFactory.create_root(LogConfig.from_params(level="warning")))
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


def scheduler(rt: Runtime, **kwargs: Any) -> Scheduler:
    return Scheduler(rt, SchedulerPolicy(**kwargs))


# -- jobs: module level, so a worker imports them -----------------------------


def pid() -> int:
    return os.getpid()


async def apid() -> int:
    return os.getpid()


def spawns(target: Target) -> tuple[int, int]:
    """Its own pid, and the pid of a sub-job spawned with *target*."""
    return os.getpid(), this_task().spawn(pid, target=target).wait(timeout=DUE)


async def aspawns(target: Target) -> tuple[int, int]:
    """spawns(), a coroutine with a coroutine for its sub-job."""
    return os.getpid(), await this_task().spawn(apid, target=target)


def fails(message: str) -> None:
    raise ValueError(message)


def spawns_one_that_fails(message: str) -> str:
    try:
        this_task().spawn(fails, message, target=Target.GLOBAL).wait(timeout=DUE)
    except ValueError as e:
        return str(e)
    return "no error"


def sends(said: Chan[str], word: str) -> None:
    said.send(word, timeout=DUE)


def spawns_a_sender(said: Chan[str], word: str) -> None:
    """Hand *said*, of the scheduling process, on to a sub-job."""
    this_task().spawn(sends, said, word, target=Target.GLOBAL).wait(timeout=DUE)


def until_stopped(up: Chan[int]) -> bool:
    """Report its pid, then return once its stop is set."""
    up.send(os.getpid(), timeout=DUE)
    return this_task().stop.wait(DUE)


def cancels_its_sub_job(up: Chan[int]) -> tuple[int, bool]:
    """The pid its sub-job ran in, and whether that saw its stop."""
    sub = this_task().spawn(until_stopped, up, target=Target.GLOBAL)
    ran_in = up.recv(timeout=DUE)
    sub.cancel()
    return ran_in, sub.wait(timeout=DUE)


def kills_its_sub_job(up: Chan[int]) -> str:
    """How the wait for a sub-job ends that returns as it is killed."""
    sub = this_task().spawn(until_stopped, up, target=Target.GLOBAL)
    up.recv(timeout=DUE)
    sub.kill()
    try:
        return f"returned {sub.wait(timeout=DUE)}"
    except TaskLostError:
        return "lost"


def told(up: Chan[str], go: Chan[None]) -> None:
    """Report running, and return once *go* closes."""
    up.send("running", timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        go.recv(timeout=DUE)


def waits_once_told(up: Chan[str], go: Chan[None]) -> None:
    """Once told(), wait for a sub-job, which reports."""
    told(up, go)
    this_task().spawn(sends, up, "sub-job", target=Target.GLOBAL).wait(timeout=DUE)


async def awaits_one_until_stopped(up: Chan[int]) -> None:
    """Await a sub-job that reports, and runs until it is stopped."""
    await this_task().spawn(until_stopped, up, target=Target.GLOBAL)


async def holds(up: Chan[int], go: Chan[None]) -> None:
    """Report, and hold an async slot until *go* closes."""
    await up.asend(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        await go.arecv(timeout=DUE)


def one() -> int:
    return 1


def chain(depth: int) -> int:
    """The length of a chain of *depth* sub-jobs, each waiting for the next."""
    if depth == 0:
        return 1
    return 1 + this_task().spawn(chain, depth - 1, target=Target.GLOBAL).wait(DUE)


async def achain(depth: int) -> int:
    """chain(), of coroutines."""
    if depth == 0:
        return 1
    return 1 + await this_task().spawn(achain, depth - 1, target=Target.GLOBAL)


def mixed(depth: int) -> int:
    """chain(), every other one a coroutine."""
    if depth == 0:
        return 1
    return 1 + this_task().spawn(amixed, depth - 1, target=Target.GLOBAL).wait(DUE)


async def amixed(depth: int) -> int:
    if depth == 0:
        return 1
    return 1 + await this_task().spawn(mixed, depth - 1, target=Target.GLOBAL)


def through_a_local_task(depth: int) -> int:
    """chain(), waited for by a task of its own worker."""
    return this_task().spawn(chain, depth).wait(DUE)


def through_an_isolated_task(depth: int) -> int:
    """chain(), waited for by a task in a worker of its own."""
    return 1 + this_task().spawn(chain, depth - 1, target=Target.ISOLATED).wait(DUE)


def by_chan(depth: int) -> int:
    """chain(), its length received on a Chan."""
    length: Chan[int] = Chan(1)
    this_task().spawn(sends_length, length, depth - 1, target=Target.GLOBAL)
    return 1 + length.recv(timeout=DUE)


def sends_length(length: Chan[int], depth: int) -> None:
    length.send(chain(depth), timeout=DUE)


def once_accepted(depth: int) -> int:
    """chain(), waited for once it is placed."""
    sub = this_task().spawn(chain, depth - 1, target=Target.GLOBAL)
    sub.wait_accepted(DUE)
    return 1 + sub.wait(DUE)


def in_a_group(depth: int) -> int:
    """chain(), waited for as a Group's."""
    group = Group(this_task())
    group.spawn(chain, depth - 1, target=Target.GLOBAL)
    return 1 + sum(group.wait(DUE))


def until(happened: Callable[[], bool]) -> None:
    """Return once *happened*(): nothing signals a change of load()."""
    assert wait_until(happened, DUE)


class TestEverySlotTaken:
    """A job that waits for a task it spawned gives its slot back meanwhile."""

    @pytest.mark.parametrize(
        "job",
        [
            chain,
            achain,
            mixed,
            through_a_local_task,
            through_an_isolated_task,
            by_chan,
            once_accepted,
            in_a_group,
        ],
    )
    def test_jobs_that_wait_for_their_sub_jobs_all_end(
        self, rt: Runtime, job: Any
    ) -> None:
        """One worker, with one slot of each kind."""
        sched = scheduler(rt, max_workers=1, sync_slots=1, async_slots=1)
        assert sched.spawn(job, 4).wait(timeout=DUE) == 5

    @pytest.mark.parametrize("kind", list(TaskKind))
    def test_jobs_that_hold_every_slot_wait_for_sub_jobs(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """Two workers with one sync slot each, both held as the jobs spawn."""
        sched = Scheduler(rt, SchedulerPolicy(max_workers=2), kind=kind)
        up: Chan[str] = Chan(None)
        go: Chan[None] = Chan(0)
        jobs = [sched.spawn(waits_once_told, up, go) for _ in range(2)]
        assert [up.recv(timeout=DUE) for _ in jobs] == ["running", "running"]
        go.close()
        assert [up.recv(timeout=DUE) for _ in jobs] == ["sub-job", "sub-job"]
        for job in jobs:
            job.wait(timeout=DUE)

    @pytest.mark.parametrize("kind", [TaskKind.LOOP, TaskKind.THREAD])
    def test_a_sub_job_goes_ahead_of_the_jobs_that_wait(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """Else every job waiting would start, and hold its thread, before a
        sub-job did. To a scheduler in a process of its own the sub-job comes
        by another way than the wait for it, which may be there first."""
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=kind)
        up: Chan[str] = Chan(None)
        go: Chan[None] = Chan(0)
        first = sched.spawn(waits_once_told, up, go)
        assert up.recv(timeout=DUE) == "running"
        second = sched.spawn(sends, up, "second")
        until(lambda: sched.load().queued[SchedulerLane.SYNC] == 1)
        go.close()
        assert [up.recv(timeout=DUE) for _ in range(2)] == ["sub-job", "second"]
        for job in (first, second):
            job.wait(timeout=DUE)

    def test_a_job_cancelled_as_it_waits_leaves_the_slots_counted(
        self, rt: Runtime
    ) -> None:
        """The slot it gave back is neither lost nor given back again."""
        sched = scheduler(rt, max_workers=1)
        up: Chan[int] = Chan(None)
        go: Chan[None] = Chan(0)

        def running() -> int:
            return sched.load().workers[0].running[SchedulerLane.ASYNC]

        job = sched.spawn(awaits_one_until_stopped, up)
        up.recv(timeout=DUE)
        until(lambda: running() == 0)
        job.cancel()
        with pytest.raises(StoppedError):
            job.wait(timeout=DUE)
        holding = sched.spawn(holds, up, go)
        up.recv(timeout=DUE)
        until(lambda: running() == 1)
        go.close()
        holding.wait(timeout=DUE)
        until(lambda: running() == 0)

    def test_a_worker_whose_job_waits_is_not_idle(self, rt: Runtime) -> None:
        """Its job runs on there: no policy is to take the worker for idle."""
        sched = scheduler(rt, max_workers=1)
        up: Chan[int] = Chan(None)
        job = sched.spawn(awaits_one_until_stopped, up)
        up.recv(timeout=DUE)
        until(lambda: not sched.load().workers[0].running[SchedulerLane.ASYNC])
        assert sched.load().workers[0].idle_since is None
        job.cancel()
        assert job.join(timeout=DUE)


class TestASubJob:
    @pytest.mark.parametrize("job", [spawns, aspawns])
    def test_runs_in_a_worker_not_in_the_scheduling_process(
        self, rt: Runtime, job: Any
    ) -> None:
        sched = scheduler(rt, max_workers=2)
        parent, sub = sched.spawn(job, Target.GLOBAL).wait(timeout=DUE)
        assert os.getpid() not in (parent, sub)

    def test_isolated_runs_in_a_worker_of_its_own(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=2)
        parent, sub = sched.spawn(spawns, Target.ISOLATED).wait(timeout=DUE)
        assert len({os.getpid(), parent, sub}) == 3

    def test_counts_as_a_job_of_the_scheduler(self, rt: Runtime) -> None:
        """It waits for a slot as any job: the one its parent gives back."""
        sched = scheduler(rt, max_workers=1, sync_slots=1)
        parent, sub = sched.spawn(spawns, Target.GLOBAL).wait(timeout=DUE)
        assert parent == sub

    def test_its_error_is_raised_to_the_job_that_waits(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=2)
        assert sched.spawn(spawns_one_that_fails, "boom").wait(timeout=DUE) == "boom"

    def test_a_chan_handed_on_reaches_it(self, rt: Runtime) -> None:
        said: Chan[str] = Chan(1)
        sched = scheduler(rt, max_workers=2)
        sched.spawn(spawns_a_sender, said, "hello").wait(timeout=DUE)
        assert said.recv(timeout=DUE) == "hello"

    def test_is_cancelled_from_the_job_that_spawned_it(self, rt: Runtime) -> None:
        up: Chan[int] = Chan(1)
        sched = scheduler(rt, max_workers=2)
        ran_in, saw_stop = sched.spawn(cancels_its_sub_job, up).wait(timeout=DUE)
        assert (ran_in != os.getpid(), saw_stop) == (True, True)

    def test_killed_as_it_returns_it_is_not_lost(self, rt: Runtime) -> None:
        """A plain sub-job runs on a thread of its worker, which its kill only
        tells: it returns, and the job that killed it gets its result."""
        up: Chan[int] = Chan(1)
        sched = scheduler(rt, max_workers=2)
        assert sched.spawn(kills_its_sub_job, up).wait(timeout=DUE) == "returned True"
