# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A thread of the runtime's own that dies, rt-io or the log thread, fails the
runtime: its tasks are cancelled, and spawn() and join() raise
RuntimeFailedError, the thread's exception its cause."""

from __future__ import annotations

import contextlib
import logging
import threading

import pytest

from appinfra.log import Logger
from appinfra.runtime import (
    ProcessExitError,
    Runtime,
    RuntimeFailedError,
    Scheduler,
    SchedulerPolicy,
    Target,
    this_task,
)
from appinfra.runtime.core.base import FAIL_THREAD
from appinfra.runtime.core.cancel.refusal import cancel_of
from appinfra.runtime.core.cross.controls import child_io
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0

# The message a Dies handler ends the thread that handles it on
DIE = "die"

# A test whose runtime thread dies: the exception it ends with reaches
# threading.excepthook, which pytest reports
DIES = pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnhandledThreadExceptionWarning"
)


class Dies(logging.Handler):
    """Raises SystemExit, a BaseException, on a record of DIE: the thread that
    handles it ends."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == DIE:
            raise SystemExit(DIE)


@pytest.fixture
def lg() -> Logger:
    logger = quiet_lg()
    logger.addHandler(Dies())
    return logger


# The tasks run these: module level, as a child finds them by name


def waits_for_stop() -> bool:
    """Return once the task is told to stop: True; False if it never was."""
    return this_task().stop.wait(DUE)


def logs_die() -> None:
    """Log the record a Dies handler ends the parent's log thread on."""
    this_task().lg.warning(DIE)


def nothing() -> None:
    """Do nothing."""


def ends_its_thread() -> None:
    """Raise past IO.guarded(), which takes an Exception only: the thread ends."""
    raise SystemExit("ended")


def ends_its_rt_io() -> None:
    """In a child: end the child's rt-io, then wait to be told to stop."""
    child_io().call_soon(ends_its_thread)
    this_task().stop.wait(DUE)


def _end_rt_io(rt: Runtime) -> None:
    """End *rt*'s rt-io; return once the failure has stopped a task."""
    running = rt.spawn(waits_for_stop)
    assert rt._io is not None  # Private: its rt-io
    rt._io.call_soon(ends_its_thread)
    assert running.wait(DUE)


def _shut(rt: Runtime) -> None:
    """Shut *rt* down after a test, failed or not; any assertion is the test's."""
    with contextlib.suppress(RuntimeFailedError):
        rt.cancel(DUE).join()


def _assert_failed(rt: Runtime, thread: str, cause: type[BaseException]) -> None:
    """*rt* has failed of *thread*'s end with *cause*: spawn() and join()
    raise it."""
    with pytest.raises(RuntimeFailedError, match=thread) as spawned:
        rt.spawn(nothing)
    assert isinstance(spawned.value.__cause__, cause)
    assert cancel_of(spawned.value) is None  # a task it ends has failed too
    with pytest.raises(RuntimeFailedError, match=thread) as shut:
        rt.cancel(DUE).join()
    assert isinstance(shut.value.__cause__, cause)


@DIES
def test_a_log_thread_that_dies_fails_the_runtime(lg: Logger) -> None:
    rt = Runtime(lg, local_config())
    rt.start()
    try:
        running = rt.spawn(waits_for_stop)
        rt.spawn(logs_die, target=Target.ISOLATED)
        assert running.wait(DUE)  # stopped by the failure
        _assert_failed(rt, "appinfra-rt-log", SystemExit)
        with pytest.raises(RuntimeFailedError):
            rt.cancel(DUE).join()  # each call raises it
    finally:
        _shut(rt)


@DIES
def test_an_rt_io_that_dies_fails_the_runtime(lg: Logger) -> None:
    rt = Runtime(lg, local_config())
    rt.start()
    try:
        running = rt.spawn(waits_for_stop)
        assert rt._io is not None  # Private: its rt-io
        rt._io.call_soon(ends_its_thread)
        assert running.wait(DUE)
        _assert_failed(rt, "appinfra-rt-io", SystemExit)
    finally:
        _shut(rt)


def test_a_failure_while_the_runtime_starts_still_ends_a_bare_join(
    lg: Logger,
) -> None:
    """rt-io dying before start() has marked the runtime started: the
    failure, with no task to cancel yet, still lets join() close and raise."""
    rt = Runtime(lg, local_config())
    rt._fail("appinfra-rt-io", SystemExit("died"))  # Private: as rt-io would
    for thread in threading.enumerate():
        if thread.name == FAIL_THREAD:
            thread.join(DUE)  # ran before start() went on, as in the race
            assert not thread.is_alive()
    rt.start()
    try:
        with pytest.raises(RuntimeFailedError, match="appinfra-rt-io"):
            rt.join(DUE)  # DUE: the failure path
    finally:
        _shut(rt)


@DIES
def test_leaving_the_with_block_raises_the_failure(lg: Logger) -> None:
    with (
        pytest.raises(RuntimeFailedError) as failed,
        Runtime(lg, local_config()) as rt,
    ):
        running = rt.spawn(waits_for_stop)
        rt.spawn(logs_die, target=Target.ISOLATED)
        assert running.wait(DUE)
    assert isinstance(failed.value.__cause__, SystemExit)


@DIES
def test_a_sched_spawn_on_a_failed_runtime_raises_the_failure(lg: Logger) -> None:
    def spawner(rt: Runtime) -> Scheduler:
        return Scheduler(rt, SchedulerPolicy(max_workers=1))

    rt = Runtime(lg, local_config(), spawner=spawner)
    rt.start()
    try:
        _end_rt_io(rt)
        with pytest.raises(RuntimeFailedError) as spawned:
            rt.spawn(nothing, target=Target.SCHED)
        assert isinstance(spawned.value.__cause__, SystemExit)
    finally:
        _shut(rt)


@DIES
def test_an_interrupt_leaving_the_with_block_wins_over_the_failure(
    lg: Logger,
) -> None:
    with pytest.raises(KeyboardInterrupt), Runtime(lg, local_config()) as rt:
        _end_rt_io(rt)
        raise KeyboardInterrupt


@DIES
def test_an_error_leaving_the_with_block_gives_way_to_the_failure(
    lg: Logger,
) -> None:
    with (
        pytest.raises(RuntimeFailedError) as failed,
        Runtime(lg, local_config()) as rt,
    ):
        _end_rt_io(rt)
        raise ValueError("a consequence")
    assert isinstance(failed.value.__context__, ValueError)


def test_a_childs_rt_io_that_dies_fails_its_task_not_the_runtime(
    lg: Logger,
) -> None:
    with Runtime(lg, local_config()) as rt:
        task = rt.spawn(ends_its_rt_io, target=Target.ISOLATED)
        with pytest.raises(ProcessExitError):
            task.wait(DUE)
        rt.spawn(nothing).wait(DUE)  # the runtime runs on
