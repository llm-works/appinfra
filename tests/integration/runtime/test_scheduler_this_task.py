# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""this_task() in a Scheduler's job: the id its Task has, in a Scope or not."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Runtime,
    Scheduler,
    SchedulerPolicy,
    Scope,
    Target,
    TaskKind,
    this_task,
)
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0

KINDS = [TaskKind.LOOP, TaskKind.THREAD, TaskKind.PROCESS]


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each worker."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


# -- jobs: module level, so a worker imports them -----------------------------


def my_id() -> int:
    return this_task().id


async def amy_id() -> int:
    return this_task().id


def ids_with_a_sub_job() -> tuple[int, int, int]:
    """Its own id, its sub-job's Task's, and the one the sub-job has inside."""
    sub = this_task().spawn(my_id, target=Target.SCHED)
    return this_task().id, sub.id, sub.wait(timeout=DUE)


# -----------------------------------------------------------------------------


class TestAJobsOwnId:
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("job", [my_id, amy_id])
    def test_is_its_tasks_id(
        self, rt: Runtime, kind: TaskKind, job: Callable[[], Any]
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=kind)
        task = sched.spawn(job)
        assert task.wait(timeout=DUE) == task.id

    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("job", [my_id, amy_id])
    def test_is_its_tasks_id_in_a_scope(
        self, rt: Runtime, kind: TaskKind, job: Callable[[], Any]
    ) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=kind)
        with Scope(sched, timeout=DUE) as scope:
            task = scope.spawn(job)
            assert task.wait(timeout=DUE) == task.id

    def test_is_its_tasks_id_on_the_worker_of_the_job_that_spawned_it(
        self, rt: Runtime
    ) -> None:
        # One worker: the sub-job runs where its spawner holds its Task
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1))
        task = sched.spawn(ids_with_a_sub_job)
        own, sub, sub_inside = task.wait(timeout=DUE)
        assert (own, sub_inside) == (task.id, sub)
