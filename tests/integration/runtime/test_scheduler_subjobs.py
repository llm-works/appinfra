# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler job's spawn with the GLOBAL or ISOLATED target: the sub-job is
a job of the same Scheduler, placed on a worker."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    NoSlotError,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Target,
    TaskLostError,
    this_task,
)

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


def spawns_once_told(up: Chan[str], go: Chan[None], leave: Chan[None]) -> None:
    """Report running; once *go* closes, spawn a sub-job, wait for it and
    report how that went; keep the slot until *leave* closes."""
    up.send("running", timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        go.recv(timeout=DUE)
    try:
        this_task().spawn(pid, target=Target.GLOBAL).wait(timeout=DUE)
    except NoSlotError:
        up.send("refused", timeout=DUE)
    else:
        up.send("ran", timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        leave.recv(timeout=DUE)


class TestEverySlotTaken:
    def test_a_sub_job_is_refused_and_no_job_hangs(self, rt: Runtime) -> None:
        """Two workers with one sync slot each, both holding a job: neither
        can have a sub-job, and each is told so as it waits for its own."""
        sched = scheduler(rt, max_workers=2, sync_slots=1)
        up: Chan[str] = Chan(None)
        go: Chan[None] = Chan(0)
        leave: Chan[None] = Chan(0)
        jobs = [sched.spawn(spawns_once_told, up, go, leave) for _ in range(2)]
        assert [up.recv(timeout=DUE) for _ in jobs] == ["running", "running"]
        go.close()
        assert [up.recv(timeout=DUE) for _ in jobs] == ["refused", "refused"]
        leave.close()  # a slot one of them gave back could run the other's
        for job in jobs:
            job.wait(timeout=DUE)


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
        """One worker with one sync slot holds the parent: the sub-job needs
        the second worker, which only the scheduler's policy starts."""
        sched = scheduler(rt, max_workers=2, min_workers=1, sync_slots=1)
        parent, sub = sched.spawn(spawns, Target.GLOBAL).wait(timeout=DUE)
        assert len({os.getpid(), parent, sub}) == 3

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
