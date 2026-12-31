# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Waits of appinfra outside runtime/, in a task: cancelling the task ends them,
and the task has stopped, not failed."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from unittest.mock import Mock

import pytest

from appinfra.log import Logger
from appinfra.rate_limit import Backoff, RateLimiter
from appinfra.runtime import Chan, Runtime, StoppedError, Task, this_task
from appinfra.runtime.core.task import TaskState
from appinfra.time import Period, Sched, Ticker
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a task that is to end early may take: the failure path, never waited out
DUE = 30.0
LONG = 3600.0


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def rt(lg: Logger) -> Iterator[Runtime]:
    with Runtime(lg, local_config()) as runtime:
        yield runtime


def _cancelled_while_waiting(
    rt: Runtime, call: Callable[..., object], waiting: Chan[None]
) -> Task:
    """Spawn *call*, cancel it once it says on *waiting* that it waits, and join it."""
    task = rt.spawn(call)
    waiting.recv(DUE)
    task.cancel(DUE)
    assert task.join(DUE)
    return task


def _tells(waiting: Chan[None]) -> Mock:
    """A logger that says on *waiting* when a wait begins: it is traced."""
    lg = Mock()
    lg.trace.side_effect = lambda *args, **kwargs: waiting.post(None)
    return lg


def test_the_rate_limiter_on_a_thread(rt: Runtime) -> None:
    waiting: Chan[None] = Chan(None)
    limiter = RateLimiter(_tells(waiting), per_minute=60.0 / LONG)
    slot = limiter.last_t

    task = _cancelled_while_waiting(
        rt, lambda: limiter.next(stop=this_task().stop), waiting
    )

    assert task.state is TaskState.STOPPED
    assert limiter.last_t == slot


def test_the_rate_limiter_in_a_coroutine(rt: Runtime) -> None:
    waiting: Chan[None] = Chan(None)
    limiter = RateLimiter(_tells(waiting), per_minute=60.0 / LONG)
    slot = limiter.last_t

    task = _cancelled_while_waiting(rt, limiter.anext, waiting)

    assert task.state is TaskState.STOPPED
    assert limiter.last_t == slot


def test_a_backoff(rt: Runtime) -> None:
    waiting: Chan[None] = Chan(None)
    backoff = Backoff(_tells(waiting), base=LONG, max_delay=LONG, jitter=False)

    task = _cancelled_while_waiting(
        rt, lambda: backoff.wait(stop=this_task().stop), waiting
    )

    assert task.state is TaskState.STOPPED
    with pytest.raises(StoppedError):
        task.wait(DUE)


def test_the_loops_end_and_their_task_returns(rt: Runtime, lg: Logger) -> None:
    """A Ticker and a Sched end as with their own stop(): the code after them runs."""
    waiting: Chan[None] = Chan(None)

    def ticks() -> str:
        for _ in Ticker(lg, secs=LONG, stop=this_task().stop):
            waiting.post(None)
        return "after the loop"

    def runs() -> str:
        sched = Sched(lg, Period.DAILY, "03:00", sleep_interval=int(LONG))
        for _ in sched.run(instant=True, stop=this_task().stop):
            waiting.post(None)
        return "after the loop"

    for loop in (ticks, runs):
        task = _cancelled_while_waiting(rt, loop, waiting)
        assert task.wait(DUE) == "after the loop"
