# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler job's arguments in its worker: a Chan among them is held as
long as the job's function holds it, not as long as the job runs."""

from __future__ import annotations

import gc
import weakref
from collections.abc import Iterator

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    Runtime,
    Scheduler,
    SchedulerPolicy,
    TaskKind,
    this_task,
)
from tests.helpers.runtime import local_config

# Seconds a wait may take at most, a worker's start included: the failure path
DUE = 30.0


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each child."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.shutdown(timeout=DUE)


# -- what the jobs call: module level, so a worker imports them -----------------


def _held(ref: weakref.ref[Chan[None]]) -> str:
    gc.collect()
    return "held" if ref() is not None else "released"


def lets_go(given: list[Chan[None]], report: Chan[str]) -> None:
    """Take the Chan in *given*, then let go of it, reporting whether it is
    held each time; then wait for the stop."""
    chan = given.pop()
    ref = weakref.ref(chan)
    report.send(_held(ref), timeout=DUE)
    del chan
    report.send(_held(ref), timeout=DUE)
    this_task().stop.wait(DUE)


async def alets_go(given: list[Chan[None]], report: Chan[str]) -> None:
    """lets_go(), on the worker's loop."""
    chan = given.pop()
    ref = weakref.ref(chan)
    await report.asend(_held(ref), timeout=DUE)
    del chan
    await report.asend(_held(ref), timeout=DUE)
    await this_task().stop.stopped()


@pytest.mark.parametrize("kind", [TaskKind.THREAD, TaskKind.LOOP])
def test_a_chan_the_function_let_go_of_is_released(rt: Runtime, kind: TaskKind) -> None:
    # Held otherwise, its export stays on the worker's link for the whole job
    sched = Scheduler(rt, SchedulerPolicy(max_workers=1), kind=TaskKind.PROCESS)
    report: Chan[str] = Chan(None)
    fn = alets_go if kind is TaskKind.LOOP else lets_go
    task = sched.spawn(fn, [Chan(None)], report)
    seen = [report.recv(timeout=DUE), report.recv(timeout=DUE)]
    assert seen == ["held", "released"]
    assert task.cancel().join(DUE)
