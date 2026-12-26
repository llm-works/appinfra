# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler job's spawn with the SCHED or ISOLATED target: the sub-job is
a job of the same Scheduler, placed on a worker."""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    Group,
    Runtime,
    Scheduler,
    SchedulerFullError,
    SchedulerPolicy,
    Target,
    TaskKind,
    TaskLostError,
    this_task,
)
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each worker."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.cancel(DUE).join()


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
        this_task().spawn(fails, message, target=Target.SCHED).wait(timeout=DUE)
    except ValueError as e:
        return str(e)
    return "no error"


def sends(said: Chan[str], word: str) -> None:
    said.send(word, timeout=DUE)


def spawns_a_sender(said: Chan[str], word: str) -> None:
    """Hand *said*, of the scheduling process, on to a sub-job."""
    this_task().spawn(sends, said, word, target=Target.SCHED).wait(timeout=DUE)


def until_stopped(up: Chan[int]) -> bool:
    """Report its pid, then return once its stop is set."""
    up.send(os.getpid(), timeout=DUE)
    return this_task().stop.wait(DUE)


def cancels_its_sub_job(up: Chan[int]) -> tuple[int, bool]:
    """The pid its sub-job ran in, and whether that saw its stop."""
    sub = this_task().spawn(until_stopped, up, target=Target.SCHED)
    ran_in = up.recv(timeout=DUE)
    sub.cancel()
    return ran_in, sub.wait(timeout=DUE)


def kills_its_sub_job(up: Chan[int]) -> str:
    """How the wait for a sub-job ends that returns as it is killed."""
    sub = this_task().spawn(until_stopped, up, target=Target.SCHED)
    up.recv(timeout=DUE)
    sub.kill()
    try:
        return f"returned {sub.wait(timeout=DUE)}"
    except TaskLostError:
        return "lost"


def chain(depth: int) -> int:
    """The length of a chain of *depth* sub-jobs, each waiting for the next."""
    if depth == 0:
        return 1
    return 1 + this_task().spawn(chain, depth - 1, target=Target.SCHED).wait(DUE)


async def achain(depth: int) -> int:
    """chain(), of coroutines."""
    if depth == 0:
        return 1
    return 1 + await this_task().spawn(achain, depth - 1, target=Target.SCHED)


def mixed(depth: int) -> int:
    """chain(), every other one a coroutine."""
    if depth == 0:
        return 1
    return 1 + this_task().spawn(amixed, depth - 1, target=Target.SCHED).wait(DUE)


async def amixed(depth: int) -> int:
    if depth == 0:
        return 1
    return 1 + await this_task().spawn(mixed, depth - 1, target=Target.SCHED)


def through_a_local_task(depth: int) -> int:
    """chain(), waited for by a task of its own worker."""
    return this_task().spawn(chain, depth).wait(DUE)


def through_an_isolated_task(depth: int) -> int:
    """chain(), waited for by a task in a worker of its own."""
    return 1 + this_task().spawn(chain, depth - 1, target=Target.ISOLATED).wait(DUE)


def by_chan(depth: int) -> int:
    """chain(), its length received on a Chan."""
    length: Chan[int] = Chan(1)
    this_task().spawn(sends_length, length, depth - 1, target=Target.SCHED)
    return 1 + length.recv(timeout=DUE)


def sends_length(length: Chan[int], depth: int) -> None:
    length.send(chain(depth), timeout=DUE)


def once_accepted(depth: int) -> int:
    """chain(), waited for once it is placed."""
    sub = this_task().spawn(chain, depth - 1, target=Target.SCHED)
    sub.wait_accepted(DUE)
    return 1 + sub.wait(DUE)


def in_a_group(depth: int) -> int:
    """chain(), waited for as a Group's."""
    group = Group(this_task())
    group.spawn(chain, depth - 1, target=Target.SCHED)
    return 1 + sum(group.wait(DUE))


class TestJobsThatWait:
    """A job that waits for a task it spawned, on the same worker."""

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
        sched = scheduler(rt, max_workers=1)
        assert sched.spawn(job, 4).wait(timeout=DUE) == 5

    @pytest.mark.parametrize("kind", list(TaskKind))
    def test_a_sub_job_past_the_limit_ends_with_the_error(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """The job that spawned it has the one place, and counts as it waits."""
        policy = SchedulerPolicy(max_workers=1, max_threads=1)
        sched = Scheduler(rt, policy, kind=kind)
        with pytest.raises(SchedulerFullError, match="max_threads=1"):
            sched.spawn(chain, 1).wait(timeout=DUE)
        assert sched.spawn(chain, 0).wait(timeout=DUE) == 1  # the place is free


class TestASubJob:
    @pytest.mark.parametrize("job", [spawns, aspawns])
    def test_runs_in_a_worker_not_in_the_scheduling_process(
        self, rt: Runtime, job: Any
    ) -> None:
        sched = scheduler(rt, max_workers=2)
        parent, sub = sched.spawn(job, Target.SCHED).wait(timeout=DUE)
        assert os.getpid() not in (parent, sub)

    def test_isolated_runs_in_a_worker_of_its_own(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=2)
        parent, sub = sched.spawn(spawns, Target.ISOLATED).wait(timeout=DUE)
        assert len({os.getpid(), parent, sub}) == 3

    def test_counts_as_a_job_of_the_scheduler(self, rt: Runtime) -> None:
        """It is placed as any job: here beside its parent."""
        sched = scheduler(rt, max_workers=1, max_threads=2)
        parent, sub = sched.spawn(spawns, Target.SCHED).wait(timeout=DUE)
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
