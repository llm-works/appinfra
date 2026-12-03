# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle, run by its one task: wait for its dependencies,
setup(), run(), then wait for its children and teardown(), moving its runner
at each step. The same for every kind: a thread runs it for a plain or
scheduled service, the event loop for an AsyncService (setup() and
teardown() off the loop). An isolated service's process runs it too, on a
runner of its own whose moves its parent's relay applies to the real one."""

from __future__ import annotations

import asyncio
import contextvars
import functools
from collections.abc import Callable
from typing import Any, Protocol

from ..log import Logger
from ..runtime import Chan, StoppedError, TaskDone, this_task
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
        """_await_deps(), awaited on the event loop, holding no thread."""
        ...

    def _started(self, runner: Runner) -> None:
        """*runner* begins its setup."""
        ...

    def _fail(
        self, runner: Runner, error: BaseException, failing: Callable[[], None]
    ) -> None:
        """End *runner*'s run as failed with *error*, unless it is ending or
        has ended; *failing* is called first, once the failure is the run's."""
        ...

    def _halt_children(self, runner: Runner) -> tuple[Runner, ...]:
        """Tell *runner*'s children to stop; returns them, to wait for."""
        ...

    def _leave(self, runner: Runner, state: State) -> None:
        """*runner* leaves the runtime in *state*."""
        ...


def run_thread(host: Host, runner: Runner) -> None:
    """The task of a plain or scheduled service: its waits on its thread."""
    if not host._await_deps(runner):
        _stopped_first(host, runner)
        return
    if not _start(host, runner):
        return
    result, error = UNSET, None
    try:
        result = runner.service.run()
    except BaseException as e:
        error = e
    _finish(host, runner, result, error)


async def run_loop(host: Host, runner: Runner) -> None:
    """The task of an AsyncService: its run() and its waits on the loop,
    setup() and teardown() on the loop's executor, which a wait never holds:
    any number of services may wait. A stop cancels it: the run's cancel is
    its stop. One that lands while a step runs off the loop waits for that
    step, which the stop's token tells what to do; one between setup() and
    the run ends it as stopped, the run never begun."""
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
    """Await until each of *children* has left. A stop cancelling the task
    meanwhile is absorbed, as _off_loop() absorbs it: the children are told
    to stop already, and the end must reach teardown and the leave."""
    for child in children:
        while True:
            try:
                await child._cond.await_for(child._left)
                break
            except asyncio.CancelledError:
                continue  # await_for() left nothing behind: wait again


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
    """Its dependencies running: set up, move to STARTING and watch health.

    Returns:
        True if the run is to follow; False if the service has ended.
    """
    service = runner.service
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
        this_task().spawn(_poll_health, host, runner, name="health")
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
    """The run has ended: record how, stop the token and the children, wait
    for them on this thread, tear down, then leave in the state the end
    gives."""
    told, children = _end_run(host, runner, result, error)
    for child in children:
        child._wait(child._left, None)
    _close(host, runner, told)


def _end_run(
    host: Host, runner: Runner, result: Any, error: BaseException | None
) -> tuple[bool, tuple[Runner, ...]]:
    """Record how the run ended, stop its token and its children.

    Returns:
        Whether it was told to stop, and the children to wait for.
    """
    service = runner.service
    told = service.stopping.is_set()
    _record(runner, result, error, told)
    if told and runner._err is None:  # its parent's end stopped it, say
        runner._move_if(_LIVE, State.STOPPING)
    service.stopping.stop()
    return told, host._halt_children(runner)


def _close(host: Host, runner: Runner, told: bool) -> None:
    """Its children gone: tear down, then leave in the state the end gives."""
    service = runner.service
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
    """Make each move the process's runner made, until the process task's
    end. A move from a state the runner has left is not made: a stop moved
    it to STOPPING meanwhile, as a stop does a runner in this process. The
    moves run their hooks off the loop, which a slow hook would stall."""
    async for report in reports:
        if isinstance(report, TaskDone):
            reports.close()
            await asyncio.to_thread(_ended, host, runner, report)
        else:
            old, new = report
            await asyncio.to_thread(runner._move_if, (old,), new)


def _ended(host: Host, runner: Runner, end: TaskDone) -> None:
    """The isolated service's process has ended: leave as its lifecycle
    ended, STOPPED if a stop moved it to STOPPING, as _final() says; or, if
    the process died or its outcome did not cross, as that ends a run."""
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
    """An isolated service's lifecycle, in its process: the one every service
    runs, on a runner of its own whose moves go to the parent on *reports*.
    Its logger forwards to the parent's (*log_config*, a queue config); its
    token is this task's, whose stop cancels an async run, as in the parent.

    Returns:
        How it ended: its state, its error and its result.
    """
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
    """An async service's lifecycle on the child's loop, as a task of this
    one, cancelled once this one's token is stopped, as the parent's stop
    cancels it in the runtime's process."""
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
    """The host of an isolated service's lifecycle, in its process: the
    runtime waited for its dependencies and started it there; it spawns no
    children; it ends as the process task's outcome."""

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
        """Fail the run with *error*, unless it is ending or has ended: its
        token, whose stop cancels an async run (isolated_main()); *failing*
        is called first, once the failure is the run's."""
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
