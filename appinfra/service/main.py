# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle, run by its one task: wait for its dependencies,
setup(), run(), then wait for its children and teardown(), moving its runner
at each step. A thread runs it for a plain or scheduled service; the event
loop for an AsyncService, setup() and teardown() off the loop; and for an
isolated one, its process runs it, a relay on the loop moving the runner."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
from typing import Any, Protocol

from ..log import Logger
from ..runtime import Chan, StoppedError, TaskDone, this_task
from .base import Service
from .errors import RunError, SetupError
from .runner import UNSET, Runner
from .state import State

# Seconds between two health checks of a service starting
HEALTH_INTERVAL = 0.1

# What an isolated service's process reports, on its report channel
SET_UP, UP = "set-up", "up"

# States of a service whose run is under way
_LIVE = (State.STARTING, State.RUNNING, State.IDLE)


class Host(Protocol):
    """The runtime a service's lifecycle runs in, as the lifecycle calls it."""

    def _await_deps(self, runner: Runner) -> bool:
        """Wait for *runner*'s dependencies to run; False if stopped first."""
        ...

    def _started(self, runner: Runner) -> None:
        """*runner* begins its setup."""
        ...

    def _fail(self, runner: Runner, error: BaseException) -> None:
        """End *runner*'s run as failed with *error*."""
        ...

    def _stop_children(self, runner: Runner) -> None:
        """Stop *runner*'s children and wait for them."""
        ...

    def _leave(self, runner: Runner, state: State) -> None:
        """*runner* leaves the runtime in *state*."""
        ...


# -- in this process ----------------------------------------------------------------


def run_thread(host: Host, runner: Runner) -> None:
    """The task of a plain or scheduled service."""
    if not _start(host, runner):
        return
    result, error = UNSET, None
    try:
        result = runner.service.run()
    except BaseException as e:
        error = e
    _finish(host, runner, result, error)


async def run_loop(host: Host, runner: Runner) -> None:
    """The task of an AsyncService: its run() on the loop, the rest on
    threads. A stop cancels it: the run's cancel is its stop. One that lands
    while a step runs off the loop waits for that step, which the stop's
    token tells what to do; one between setup() and the run ends it as
    stopped, the run never begun."""
    if not await _off_loop(_start, host, runner):
        return
    result: Any = UNSET
    error: BaseException | None = None
    if runner.service.stopping.is_set():
        error = StoppedError()
    else:
        try:
            result = await runner.service.run()
        except asyncio.CancelledError:
            error = StoppedError()
        except Exception as e:
            error = e
    await _off_loop(_finish, host, runner, result, error)


async def _off_loop(fn: Any, *args: Any) -> Any:
    """*fn*(*args*) on a thread, in this task's context, awaited to its end
    even if this task is cancelled meanwhile: a step of the lifecycle is
    never left half done. A plain future, not a task: an idle service keeps
    nothing of it."""
    call = functools.partial(contextvars.copy_context().run, fn, *args)
    step = asyncio.get_running_loop().run_in_executor(None, call)
    while True:
        try:
            return await asyncio.shield(step)
        except asyncio.CancelledError:
            if step.done():
                return step.result()


def _start(host: Host, runner: Runner) -> bool:
    """Wait for the dependencies, set up, move to STARTING and watch health.

    Returns:
        True if the run is to follow; False if the service has ended.
    """
    service = runner.service
    if not host._await_deps(runner):
        _stopped_first(host, runner)
        return False
    host._started(runner)
    try:
        if _overrides(service, "setup"):
            service.setup()
    except Exception as e:
        service.lg.warning(
            "service failed to start", extra={"service": runner.name, "exception": e}
        )
        runner._err = SetupError.of(runner.name, e)
        service.stopping.stop()
        host._leave(runner, State.FAILED)
        return False
    runner._move(State.INITD)
    runner._move(State.STARTING)
    if service.stopping.is_set():  # stopped during setup(): it never runs
        runner._move(State.STOPPING)
        _finish(host, runner, UNSET, None)
        return False
    _watch_health(host, runner)
    return True


def _stopped_first(host: Host, runner: Runner) -> None:
    """Stopped before it started: STOPPED, a ready() on it told why."""
    runner._err = RunError(runner.name, "the runtime stopped first")
    host._leave(runner, State.STOPPED)


def _watch_health(host: Host, runner: Runner) -> None:
    """RUNNING at once, or once is_healthy() says so if the service has one:
    checked on a subtask, which ends with this task."""
    if _overrides(runner.service, "is_healthy"):
        this_task().spawn(_poll_health, host, runner)
    else:
        runner._move_if((State.STARTING,), State.RUNNING)


def _poll_health(host: Host, runner: Runner) -> None:
    """Ask is_healthy() every HEALTH_INTERVAL seconds until it says so, while
    the service starts; one that raises fails the run."""
    token = runner.service.stopping
    while not token.is_set() and runner.state == State.STARTING:
        try:
            healthy = runner.service.is_healthy()
        except Exception as e:
            runner.service.lg.warning(
                "service health check failed",
                extra={"service": runner.name, "exception": e},
            )
            host._fail(runner, e)
            return
        if healthy:
            runner._move_if((State.STARTING,), State.RUNNING)
            return
        token.wait(HEALTH_INTERVAL)


def _finish(
    host: Host, runner: Runner, result: Any, error: BaseException | None
) -> None:
    """The run has ended: record how, stop the token, wait for the children,
    tear down, then leave in the state the end gives."""
    service = runner.service
    told = service.stopping.is_set()
    _record(runner, result, error, told)
    if told and runner._err is None:  # its parent's end stopped it, say
        runner._move_if(_LIVE, State.STOPPING)
    service.stopping.stop()
    host._stop_children(runner)
    if _overrides(service, "teardown"):
        try:
            service.teardown()
        except Exception as e:
            service.lg.warning(
                "teardown failed", extra={"service": runner.name, "exception": e}
            )
    host._leave(runner, _final(runner, told))


def _record(
    runner: Runner, result: Any, error: BaseException | None, told: bool
) -> None:
    """Keep the run's error, logged, unless a failed health check failed it
    first, and a StoppedError of a run *told* to stop is none; the result
    only of a run that ended by itself."""
    stopped = isinstance(error, StoppedError) and told
    if error is not None and not stopped and runner._err is None:
        runner._err = error
        runner.service.lg.warning(
            "service failed", extra={"service": runner.name, "exception": error}
        )
    if error is None and not told:
        runner._result = result


def _final(runner: Runner, told: bool) -> State:
    """The state a run's end leaves the service in: STOPPED if *told* to stop
    and nothing failed it."""
    state, failed = runner.state, runner._err is not None
    if state == State.STOPPING or (told and not failed):
        return State.STOPPED
    if state in (State.RUNNING, State.IDLE):
        return State.FAILED if failed else State.DONE
    if state == State.STARTING and not failed and runner._result is not UNSET:
        return State.DONE  # returned before its health check passed
    return State.FAILED


# -- in a process of its own --------------------------------------------------------


async def relay(host: Host, runner: Runner, launch: Any) -> None:
    """The parent's side of an isolated service, on the loop: wait for the
    dependencies, start its process with *launch*(reports), and move the
    runner as the process reports, until its task ends."""
    if not await asyncio.to_thread(host._await_deps, runner):
        await asyncio.to_thread(_stopped_first, host, runner)
        return
    host._started(runner)
    reports: Chan[Any] = Chan(None, process=True)
    try:
        launch(reports)
    except Exception as e:  # the process never started
        runner._err = e
        runner.service.stopping.stop()
        await asyncio.to_thread(host._leave, runner, State.FAILED)
        return
    await _relay_reports(host, runner, reports)


async def _relay_reports(host: Host, runner: Runner, reports: Chan[Any]) -> None:
    """Move the runner on each report, until the process task's end."""
    async for report in reports:
        if report == SET_UP:
            runner._move(State.INITD)
            runner._move(State.STARTING)
            if runner.service.stopping.is_set():  # stopped during setup()
                runner._move(State.STOPPING)
        elif report == UP:
            runner._move_if((State.STARTING,), State.RUNNING)
        elif isinstance(report, TaskDone):
            reports.close()
            await asyncio.to_thread(_ended, host, runner, report)


def _ended(host: Host, runner: Runner, end: TaskDone) -> None:
    """The isolated service's process has ended, its teardown done there."""
    told = runner.service.stopping.is_set()
    if runner.state != State.CREATED:
        _record(runner, end.result, end.error, told)
        if told and runner._err is None:
            runner._move_if(_LIVE, State.STOPPING)
    elif not told:  # it never set up: setup() failed, or its process died
        error = end.error or RunError(runner.name, "exited before it set up")
        runner._err = runner._err or error
    runner.service.stopping.stop()
    host._leave(runner, _final(runner, told))


def isolated_main(
    service: Service, reports: Chan[Any], log_config: dict[str, Any]
) -> Any:
    """An isolated service's lifecycle, in its process: set up, report, run,
    tear down there. Its logger forwards to the parent's (*log_config*, a
    queue config); its token is this task's. Returns what run() returned.

    Raises:
        SetupError: If setup() fails; else what the run or a health check
            raised.
    """
    token = this_task().token
    lg = Logger.from_queue_config(log_config, name=f"svc/{service.name}")
    if hasattr(service, "_lg"):
        service._lg = lg
    service.stopping = token
    try:
        service.setup()
    except Exception as e:
        raise SetupError.of(service.name, e)  # noqa: B904  # of() sets the cause
    reports.send(SET_UP)
    failed: list[Exception] = []
    _report_health(lg, service, reports, failed)
    try:
        result = service.run()
    finally:
        token.stop()
        try:
            service.teardown()
        except Exception as e:
            lg.warning("teardown failed", extra={"exception": e})
    if failed:
        raise failed[0]
    return result


def _report_health(
    lg: Logger, service: Service, reports: Chan[Any], failed: list[Exception]
) -> None:
    """Report UP at once, or from a helper thread once is_healthy() says so;
    one that raises ends the run (*failed* holds its error)."""
    if not _overrides(service, "is_healthy"):
        reports.send(UP)
        return

    def check() -> None:
        """Poll is_healthy() until it says so, or the run ends."""
        token = service.stopping
        try:
            while not token.is_set():
                if service.is_healthy():
                    reports.send(UP)
                    return
                token.wait(HEALTH_INTERVAL)
        except Exception as e:
            lg.warning("service health check failed", extra={"exception": e})
            failed.append(e)
            token.stop()

    threading.Thread(target=check, name="appinfra-svc-health", daemon=True).start()


def _overrides(service: Service, method: str) -> bool:
    """True if *service* overrides Service.*method*."""
    return getattr(type(service), method) is not getattr(Service, method)
