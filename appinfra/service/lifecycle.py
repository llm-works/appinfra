# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle as the task its spawner runs: setup(), run(), teardown();
and the children its run spawns, as child tasks of that task."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
import weakref
from collections.abc import Callable, Coroutine
from typing import Any

from ..runtime import Chan, Promise, Scope, StoppedError, Task, this_task
from .base import _SPAWNER, AsyncService, Service
from .errors import HealthCheckError, RunError, SetupError
from .facts import Facts
from .handles import Handle
from .messages import Admitted, Op, aask, ask, atell, task_name, tell
from .monitor import Watching, watch
from .state import State, Verdict
from .verdicts import NEVER_STARTED

# Taken as a run makes its scope, by its first spawn: rare, so one lock for all
_MAKING_A_SCOPE = threading.Lock()

# Each child's task in this process, by its service. One alive after the
# service left was lost: its thread still uses the object
_CHILD_TASKS: weakref.WeakKeyDictionary[Service, Task] = weakref.WeakKeyDictionary()
_CHILD_TASKS_LOCK = threading.Lock()


def still_runs(service: Service) -> ValueError | None:
    """Why *service* may not run again in this process: the task of an earlier
    run of it as a child has not ended. Two runs of one object would share its
    token and its state."""
    with _CHILD_TASKS_LOCK:
        earlier = _CHILD_TASKS.get(service)
    if earlier is None or not earlier.alive():
        return None
    return ValueError(
        f"service '{service.name}' still runs: its earlier run has not ended"
    )


def run_sync(
    service: Service, facts: Facts, inbox: Chan[Any], go: Promise[None] | None = None
) -> Any:
    """The lifecycle on a thread; returns what run() returned. It settles the
    run's own *facts*, started and healthy. With *go*, it begins once the
    manager settles that: its dependencies run."""
    service.stopping = this_task().token
    if go is not None:
        go.wait()
    _setup(service)
    watching: Watching | None = None
    try:
        watching = _started(service, facts, inbox)
        if watching is None:
            tell(inbox, Op.CHANGED)  # healthy: what waits for it may start
        return _run_sync(service, facts.key, inbox)
    except StoppedError:
        if watching is None or watching.error is None:
            raise
        raise HealthCheckError(service.name, watching.error) from watching.error
    finally:
        if watching is not None:
            watching.over.stop()  # the run has ended: probed no more
        _teardown(service)


# Here and in run_async(), on an idle service's stack: plain try blocks, where
# a context manager's generator would stay alive, and cost, for every service


def _run_sync(service: Service, key: int, inbox: Chan[Any]) -> Any:
    """run(), spawning children through a spawner of its own: they are
    stopped and waited for as it ends, before the teardown."""
    spawner = ChildSpawner(key, inbox)
    _SPAWNER.set(spawner)  # in this task's context, which ends with the run
    try:
        return _unless_stopped(service, service.run())
    except StoppedError as e:
        if service.stopping.is_set():
            raise
        raise _foreign_stop(service, e) from e
    finally:
        spawner.close()  # teardown() still finds it: closed, it refuses


async def run_async(
    service: AsyncService,
    facts: Facts,
    inbox: Chan[Any],
    go: Promise[None] | None = None,
) -> Any:
    """The lifecycle on an event loop, setup() and teardown() on threads;
    *facts* and *go* as run_sync()."""
    service.stopping = this_task().token
    if go is not None:
        await go
    await _off_loop(_setup, service)
    watching: Watching | None = None
    try:
        watching = _started(service, facts, inbox)
        if watching is None:
            await atell(inbox, Op.CHANGED)  # a proxy's send() would block
        # As _run_sync(), inline: a coroutine of its own would cost every idle
        # service its frame. A cancel of the run is raised once the children ended
        spawner = ChildSpawner(facts.key, inbox)
        _SPAWNER.set(spawner)
        try:
            return _unless_stopped(service, await service.run())
        except StoppedError as e:
            if service.stopping.is_set():
                raise
            raise _foreign_stop(service, e) from e
        finally:
            await spawner.aclose()
    except (StoppedError, asyncio.CancelledError):
        if watching is None or watching.error is None:
            raise
        raise HealthCheckError(service.name, watching.error) from watching.error
    finally:
        if watching is not None:
            watching.over.stop()
        await _off_loop(_teardown, service)


def _teardown(service: Service) -> None:
    """Run teardown(); its failure is logged, and the run's outcome stands."""
    try:
        service.teardown()
    except Exception as e:
        extra = {"service": service.name, "exception": e}
        service.lg.warning("teardown failed", extra=extra)


def _setup(service: Service) -> None:
    """Run setup(); its failure as a SetupError."""
    try:
        service.setup()
    except SetupError:
        raise
    except Exception as e:
        raise SetupError.of(service.name, e) from e


def _foreign_stop(service: Service, stop: StoppedError) -> RunError:
    """The failure a StoppedError out of a run never told to stop ends it
    with: another service's wait raised it, and the run let it through."""
    return RunError(service.name, f"raised a stop it was not given: {stop}")


def _unless_stopped(service: Service, result: Any) -> Any:
    """*result*, unless the run returned it after its stop: StoppedError then,
    however the stop came (the manager, a parent, the runtime)."""
    if service.stopping.is_set():
        raise StoppedError()
    return result


def _checks_health(service: Service) -> bool:
    """True if *service* has a health check of its own."""
    return type(service).is_healthy is not Service.is_healthy


def _started(service: Service, facts: Facts, inbox: Chan[Any]) -> Watching | None:
    """setup() has returned: settle that the run started, and that it is
    healthy if it has no check of its own; with one, return the watch its
    monitor settles that by. StoppedError if it was stopped during setup()."""
    if service.stopping.is_set():  # a cancel absorbed by setup() too
        raise StoppedError()
    facts.started.settle(None)
    if _checks_health(service):
        return watch(service, facts, inbox)
    facts.healthy.settle(Verdict(State.RUNNING, None, None))
    return None


# -- children -----------------------------------------------------------------------


class ChildSpawner:
    """What a run's Service.spawn() goes through: the manager takes the child
    in, and its task is spawned in a scope of the run's, which close() stops
    and waits for. The scope is made by the first spawn: a run that spawns
    nothing, as most do, costs none."""

    __slots__ = ("_closed", "_inbox", "_key", "_run", "_scope")

    def __init__(self, key: int, inbox: Chan[Any]) -> None:
        self._key = key
        self._inbox = inbox
        self._run = this_task()  # the run's task: its children's spawner
        self._scope: Scope | None = None
        self._closed = False  # under _MAKING_A_SCOPE

    def close(self) -> None:
        """Refuse spawns from now on; stop the children still running, and
        wait for each."""
        scope = self._closing()
        if scope is not None:
            scope.close()

    async def aclose(self) -> None:
        """close(), on the loop; a cancel of the caller is raised once the
        children have ended."""
        scope = self._closing()
        if scope is not None:
            await scope.aclose()

    def _closing(self) -> Scope | None:
        """Refuse spawns from now on; the scope, if a spawn made one."""
        with _MAKING_A_SCOPE:  # no scope is made after this
            self._closed = True
            return self._scope

    def _children(self) -> Scope:
        """The run's scope, made by the first spawn."""
        with _MAKING_A_SCOPE:  # the run and a task of its own may spawn at once
            if self._closed:
                raise RuntimeError("the run has ended: it spawns no more children")
            if self._scope is None:
                self._scope = Scope(self._run)
            return self._scope

    def spawn(self, child: Service) -> Handle:
        """Have the manager take *child* in, then start its task."""
        if _on_a_loop():
            raise RuntimeError(
                "spawn() would block the event loop; await aspawn() there"
            )
        self._check(child)
        # Off the run's token: a stop landing now would end the wait with the
        # child taken in, and nobody to say its task will never exist
        admitted: Admitted = _off_token(ask, self._inbox, Op.ADMIT, self._key, child)
        try:
            return self._start(child, admitted)
        except BaseException as e:
            _off_token(tell, self._inbox, Op.UNSPAWNED, admitted.facts.key, e)
            raise

    async def aspawn(self, child: Service) -> Handle:
        """spawn(), awaited on the event loop."""
        self._check(child)
        asking = aask(self._inbox, Op.ADMIT, self._key, child)
        admitted, cancel = await _through_cancels(asking)
        try:
            if cancel is not None:  # stopped as the child was taken in
                raise cancel
            return self._start(child, admitted)
        except BaseException as e:
            telling = atell(self._inbox, Op.UNSPAWNED, admitted.facts.key, e)
            await _through_cancels(telling)
            raise

    def _check(self, child: Service) -> None:
        """Refuse a spawn this run cannot make."""
        if self._closed:  # read without the lock: _children() checks again
            raise RuntimeError("the run has ended: it spawns no more children")
        if self._run.token.is_set():
            raise StoppedError("the run is told to stop")
        running = still_runs(child)
        if running is not None:
            raise running

    def _start(self, child: Service, admitted: Admitted) -> Handle:
        """Spawn *child*'s lifecycle as a child task of the run; StoppedError
        if the run was stopped as the child was taken in."""
        facts, go = admitted
        if self._run.token.is_set():
            raise StoppedError(NEVER_STARTED)
        job = run_async if isinstance(child, AsyncService) else run_sync
        name = task_name(child.name, facts.key)
        task = self._children().spawn(
            job, child, facts, self._inbox, go, name=name, done=self._inbox
        )
        with _CHILD_TASKS_LOCK:
            _CHILD_TASKS[child] = task
        # Not home: the run may be in a worker, its facts copies
        return Handle._of(self._inbox, facts, task, home=False)


def _on_a_loop() -> bool:
    """True if the caller runs on an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _off_token(fn: Callable[..., Any], *args: Any) -> Any:
    """*fn*(*args*) in an empty context: the calling task's stop does not end
    a wait in it."""
    return contextvars.Context().run(fn, *args)


async def _through_cancels(
    step: Coroutine[Any, Any, Any],
) -> tuple[Any, asyncio.CancelledError | None]:
    """Await *step* to its end, off the calling task's token and through every
    cancel of the caller; returns what it returned, and the last cancel, for
    the caller to raise. Raises what the step raised."""
    running = asyncio.get_running_loop().create_task(
        step, context=contextvars.Context()
    )
    cancel: asyncio.CancelledError | None = None
    while not running.done():
        try:
            await asyncio.shield(running)
        except asyncio.CancelledError as e:
            if running.cancelled():  # not the caller's: the loop is ending
                raise
            cancel = e
        except Exception:  # the step's own: raised by result() below
            break
    return running.result(), cancel


async def _off_loop(fn: Callable[..., Any], *args: Any) -> Any:
    """*fn*(*args*) on a thread, awaited to its end even if this task is cancelled."""
    call = functools.partial(contextvars.copy_context().run, fn, *args)
    step = asyncio.get_running_loop().run_in_executor(None, call)
    while True:
        try:
            return await asyncio.shield(step)
        except asyncio.CancelledError:
            if step.done():
                return step.result()
