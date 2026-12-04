# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle, run by its one task: wait for its dependencies,
setup(), run(), then wait for its children and teardown(), moving its runner
at each step."""

from __future__ import annotations

import asyncio
import contextvars
import functools
from collections.abc import Callable
from typing import Any, Protocol

from ..log import Logger
from ..runtime import Chan, StoppedError, TaskDone, TaskKilled, this_task
from ..runtime.core.thread import hard_stopped, kill_in_steps, killable
from .base import AsyncService, Service
from .errors import RunError, SetupError
from .runner import UNSET, Runner
from .state import State

# Seconds between two health checks of a service starting
HEALTH_INTERVAL = 0.1

# States of a service whose run is under way
_LIVE = (State.STARTING, State.RUNNING, State.IDLE)


class Host(Protocol):
    """The runtime a service's lifecycle runs in, as the lifecycle calls it."""

    def _await_deps(self, runner: Runner) -> bool:
        """Wait for *runner*'s dependencies to run; False if stopped first."""
        ...

    async def _await_deps_on_loop(self, runner: Runner) -> bool:
        """_await_deps(), awaited on the event loop."""
        ...

    def _started(self, runner: Runner) -> None:
        """*runner* begins its setup."""
        ...

    def _fail(
        self, runner: Runner, error: BaseException, failing: Callable[[], None]
    ) -> None:
        """Fail *runner*'s run with *error*, unless it is ending or has ended;
        *failing* is called before the run is stopped."""
        ...

    def _halt_children(self, runner: Runner) -> tuple[Runner, ...]:
        """Tell *runner*'s children to stop, and return them."""
        ...

    def _leave(self, runner: Runner, state: State) -> None:
        """*runner* leaves the runtime in *state*."""
        ...


@kill_in_steps
def run_thread(host: Host, runner: Runner) -> None:
    """The task of a plain or scheduled service: its lifecycle, on a thread.

    A hard stop of the task is raised in setup(), run() or teardown() alone;
    one that comes between them is held back, and seen at the next step.
    """
    if not host._await_deps(runner):
        _stopped_first(host, runner)
        return
    if not _start(host, runner):
        return
    result, error = UNSET, None
    try:
        result = killable(runner.service.run, even_killed=False)
    except BaseException as e:
        error = e
    _finish(host, runner, result, error)


async def run_loop(host: Host, runner: Runner) -> None:
    """The task of an AsyncService: its lifecycle, on the event loop."""
    if not await host._await_deps_on_loop(runner):
        await _off_loop(_stopped_first, host, runner)
        return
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
        except BaseException as e:  # as run_thread: nothing skips the end
            error = e
    told, children = await _off_loop(_end_run, host, runner, result, error)
    await _children_left(children)
    await _off_loop(_close, host, runner, told)


async def _children_left(children: tuple[Runner, ...]) -> None:
    """Await until each of *children* has left, absorbing a cancel meanwhile."""
    for child in children:
        while True:
            try:
                await child._cond.await_for(child._left)
                break
            except asyncio.CancelledError:
                continue  # await_for() left nothing behind: wait again


async def _off_loop(fn: Any, *args: Any) -> Any:
    """*fn*(*args*) on a thread, awaited to its end even if this task is cancelled."""
    call = functools.partial(contextvars.copy_context().run, fn, *args)
    step = asyncio.get_running_loop().run_in_executor(None, call)
    while True:
        try:
            return await asyncio.shield(step)
        except asyncio.CancelledError:
            if step.done():
                return step.result()


def _start(host: Host, runner: Runner) -> bool:
    """Set up, move to STARTING and watch health; False if the service has ended."""
    service = runner.service
    host._started(runner)
    try:
        if _overrides(service, "setup"):
            killable(service.setup, even_killed=False)
        elif hard_stopped():
            raise TaskKilled()
    except TaskKilled:  # hard-stopped in setup(): it leaves, as stopped
        service.stopping.stop()
        host._leave(runner, State.STOPPED)
        raise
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
    """Leave as STOPPED: *runner* was stopped before it started."""
    runner._err = RunError(runner.name, "the runtime stopped first")
    host._leave(runner, State.STOPPED)


def _watch_health(host: Host, runner: Runner) -> None:
    """Move to RUNNING at once, or once an overridden is_healthy() says so."""
    if _overrides(runner.service, "is_healthy"):
        this_task().spawn(_poll_health, host, runner, name="health")
    else:
        runner._move_if((State.STARTING,), State.RUNNING)


def _poll_health(host: Host, runner: Runner) -> None:
    """Poll is_healthy() while the service starts; one that raises fails the run."""
    token = runner.service.stopping
    while not token.is_set() and runner.state == State.STARTING:
        try:
            healthy = runner.service.is_healthy()
        except Exception as e:
            # Logged only if it fails the run, not one ended meanwhile, and
            # before the run is stopped: logged by the time anyone sees it end
            host._fail(runner, e, functools.partial(_health_failed, runner, e))
            return
        if healthy:
            runner._move_if((State.STARTING,), State.RUNNING)
            return
        token.wait(HEALTH_INTERVAL)


def _health_failed(runner: Runner, error: Exception) -> None:
    """Log that *runner*'s health check failed its run with *error*."""
    runner.service.lg.warning(
        "service health check failed",
        extra={"service": runner.name, "exception": error},
    )


def _finish(
    host: Host, runner: Runner, result: Any, error: BaseException | None
) -> None:
    """End the run: record how, stop and await the children, tear down, leave."""
    told, children = _end_run(host, runner, result, error)
    for child in children:
        child._wait(child._left, None)
    _close(host, runner, told)
    if hard_stopped():  # the task ends as its service did: stopped
        raise TaskKilled()


def _end_run(
    host: Host, runner: Runner, result: Any, error: BaseException | None
) -> tuple[bool, tuple[Runner, ...]]:
    """Record how the run ended and stop its children; return whether it was
    told to stop, and the children."""
    service = runner.service
    # A hard stop is a stop, whoever asked for it
    told = service.stopping.is_set() or isinstance(error, TaskKilled) or hard_stopped()
    _record(runner, result, error, told)
    if told and runner._err is None:  # its parent's end stopped it, say
        runner._move_if(_LIVE, State.STOPPING)
    service.stopping.stop()
    return told, host._halt_children(runner)


def _close(host: Host, runner: Runner, told: bool) -> None:
    """Tear down, then leave in the state the run's end gives."""
    service = runner.service
    if _overrides(service, "teardown"):
        try:
            killable(service.teardown, even_killed=True)
        except TaskKilled:
            pass  # seen below, as one that came before teardown()
        except Exception as e:
            service.lg.warning(
                "teardown failed", extra={"service": runner.name, "exception": e}
            )
    if hard_stopped():  # a hard stop is a stop, whenever it came
        told = True
        if runner._err is None:  # a failed run stays failed
            runner._move_if(_LIVE, State.STOPPING)
    host._leave(runner, _final(runner, told))


def _record(
    runner: Runner, result: Any, error: BaseException | None, told: bool
) -> None:
    """Keep the run's error, logged, or the result of a run that ended by itself."""
    stopped = isinstance(error, (StoppedError, TaskKilled)) and told
    if error is not None and not stopped and runner._err is None:
        runner._err = error
        runner.service.lg.warning(
            "service failed", extra={"service": runner.name, "exception": error}
        )
    if error is None and not told:
        runner._result = result


def _final(runner: Runner, told: bool) -> State:
    """The state a run's end leaves the service in."""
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
    """The parent's side of an isolated service: start its process with
    *launch*(reports), and move the runner as the process reports."""
    if not await host._await_deps_on_loop(runner):
        await asyncio.to_thread(_stopped_first, host, runner)
        return
    host._started(runner)
    reports: Chan[Any] = Chan(None)
    try:
        launch(reports)
    except Exception as e:  # the process never started
        runner._err = e
        runner.service.stopping.stop()
        await asyncio.to_thread(host._leave, runner, State.FAILED)
        return
    await _relay_reports(host, runner, reports)


async def _relay_reports(host: Host, runner: Runner, reports: Chan[Any]) -> None:
    """Make each move the process's runner made, until the process task's end."""
    async for report in reports:
        if isinstance(report, TaskDone):
            reports.close()
            await asyncio.to_thread(_ended, host, runner, report)
        else:
            old, new = report
            await asyncio.to_thread(runner._move_if, (old,), new)


def _ended(host: Host, runner: Runner, end: TaskDone) -> None:
    """Leave in the state the isolated service's process ended with."""
    if end.error is None:
        state, runner._err, result = end.result
        if state == State.DONE:
            runner._result = result
        if runner.state == State.STOPPING:
            state = State.STOPPED
    else:
        told = runner.service.stopping.is_set()
        _record(runner, UNSET, end.error, told)
        if told and runner._err is None:
            runner._move_if(_LIVE, State.STOPPING)
        state = _final(runner, told)
    runner.service.stopping.stop()
    host._leave(runner, state)


def isolated_main(
    service: Service, reports: Chan[Any], log_config: dict[str, Any]
) -> tuple[State, BaseException | None, Any]:
    """An isolated service's lifecycle, in its process, its moves sent on
    *reports*; returns its final state, its error and its result."""
    token = this_task().token
    lg = Logger.from_queue_config(log_config, name=f"svc/{service.name}")
    if hasattr(service, "_lg"):
        service._lg = lg
    service.stopping = token
    runner = Runner(service)
    runner.on_state_change(lambda _name, old, new: reports.send((old, new)))
    host = _ChildHost()
    if isinstance(service, AsyncService):
        _on_the_loop(host, runner)
    else:  # this task's own thread, the child's main: signals reach the run
        run_thread(host, runner)
    result = None if runner._result is UNSET else runner._result
    return runner.state, runner._err, result


def _on_the_loop(host: Host, runner: Runner) -> None:
    """An async service's lifecycle on the child's loop, cancelled on a stop."""
    task = this_task().spawn(run_loop, host, runner, name=runner.name)

    def cancel_task() -> None:  # cancel() returns the task, a callback nothing
        task.cancel()

    cancel = this_task().token._on_stop(cancel_task)
    try:
        task.wait()
    except StoppedError:  # stopped before its lifecycle began
        _stopped_first(host, runner)
    finally:
        cancel()


class _ChildHost:
    """The host of an isolated service's lifecycle, in its process."""

    def _await_deps(self, runner: Runner) -> bool:
        """Waited for already, by the runtime."""
        return True

    async def _await_deps_on_loop(self, runner: Runner) -> bool:
        """Waited for already, by the runtime."""
        return True

    def _started(self, runner: Runner) -> None:
        """Told already, by the runtime."""

    def _fail(
        self, runner: Runner, error: BaseException, failing: Callable[[], None]
    ) -> None:
        """Fail the run with *error*, unless it is ending or has ended."""
        token = runner.service.stopping
        with runner._cond:
            if runner._ended or token.is_set():
                return
            if runner._err is None:
                runner._err = error
        failing()
        token.stop()

    def _halt_children(self, runner: Runner) -> tuple[Runner, ...]:
        """None: an isolated service spawns no children."""
        return ()

    def _leave(self, runner: Runner, state: State) -> None:
        """End in *state*: the outcome the parent leaves by."""
        runner._set(state, final=True)


def _overrides(service: Service, method: str) -> bool:
    """True if *service* overrides Service.*method*."""
    return getattr(type(service), method) is not getattr(Service, method)
