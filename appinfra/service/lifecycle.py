# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle as the task its spawner runs: setup(), run(), teardown();
and the children its run spawns, as child tasks of that task."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
from collections.abc import Callable, Coroutine, Iterator
from typing import Any

from ..runtime import Chan, Promise, Scope, StoppedError, this_task, was_killed
from .base import _SPAWNER, AsyncService, Service
from .errors import HealthCheckError, RunError, SetupError, message_of
from .facts import Facts
from .handles import Handle
from .messages import (
    Admitted,
    Op,
    aask,
    ask,
    atell,
    refuse_on_a_loop,
    task_name,
    tell,
)
from .monitor import Watching, watch
from .running import runs_as, still_runs
from .state import State, Verdict
from .verdicts import NEVER_STARTED

# Taken as a run makes its scope, by its first spawn: rare, so one lock for all
_MAKING_A_SCOPE = threading.Lock()


def run_sync(
    service: Service, facts: Facts, inbox: Chan[Any], go: Promise[None] | None = None
) -> Any:
    """The lifecycle on a thread; returns what run() returned. It settles the
    run's own *facts*, started and healthy. With *go*, it begins once the
    manager settles that: its dependencies run."""
    _begin(service)
    if go is not None:
        go.wait()
    with _setting_up(service):
        service.setup()
    watching: Watching | None = None
    try:
        watching = _started(service, facts, inbox)
        if watching is None:
            tell(inbox, Op.CHANGED)  # healthy: what waits for it may start
        return _run_sync(service, facts.key, inbox)
    except BaseException as e:
        if watching is None or watching.error is None:
            raise
        raise _failed_check(service, watching.error, e) from watching.error
    finally:
        with _tearing_down(service):
            service.teardown()


# Here and in run_async(), around the run, on an idle service's stack: plain try
# blocks, where a context manager's generator would stay alive, and cost, for
# every service


def _run_sync(service: Service, key: int, inbox: Chan[Any]) -> Any:
    """run(), spawning children through a spawner of its own: they are
    stopped and waited for as it ends, before the teardown."""
    spawner = ChildSpawner(service, key, inbox)
    _SPAWNER.set(spawner)  # in this task's context, which ends with the run
    try:
        return _unless_stopped(service, service.run())
    except StoppedError as e:
        if service.stopping.is_set():
            raise
        raise _foreign_stop(service, e) from e
    finally:
        service.stopping.stop()  # however it ended: teardown() may join its work
        spawner.close()  # teardown() still finds it: closed, it refuses


async def run_async(
    service: AsyncService,
    facts: Facts,
    inbox: Chan[Any],
    go: Promise[None] | None = None,
) -> Any:
    """The lifecycle on an event loop; *facts* and *go* as run_sync()."""
    _begin(service)
    if go is not None:
        await go
    with _setting_up(service):
        await service.setup()
    watching: Watching | None = None
    try:
        watching = _started(service, facts, inbox)
        if watching is None:
            await atell(inbox, Op.CHANGED)  # a proxy's send() would block
        # As _run_sync(), inline: a coroutine of its own would cost every idle
        # service its frame. A cancel of the run is raised once the children ended
        spawner = ChildSpawner(service, facts.key, inbox)
        _SPAWNER.set(spawner)
        try:
            return _unless_stopped(service, await service.run())
        except StoppedError as e:
            if service.stopping.is_set():
                raise
            raise _foreign_stop(service, e) from e
        finally:
            service.stopping.stop()
            await spawner.aclose()
    except BaseException as e:
        if watching is None or watching.error is None:
            raise
        raise _failed_check(service, watching.error, e) from watching.error
    finally:
        if _overrides(service, "teardown"):
            await _teardown_to_its_end(service)


def _begin(service: Service) -> None:
    """A run of *service* begins on the calling task, with a token of its own
    and no spawner until its run() is called."""
    # Derived, not the task's own: the run's end stops it, and the task's would
    # cancel a coroutine closing its children, and end teardown()'s Chan waits
    service.stopping = this_task().token.child()
    _SPAWNER.set(None)  # a child's task copied its parent run's: not its own


@contextlib.contextmanager
def _tearing_down(service: Service) -> Iterator[None]:
    """Around teardown(): its failure is logged, and the run's outcome stands."""
    try:
        yield
    except Exception as e:
        extra = {"service": service.name, "exception": e}
        service.lg.warning("teardown failed", extra=extra)


async def _teardown_to_its_end(service: AsyncService) -> None:
    """Run teardown() through a stop of the calling task; a kill cuts it short."""
    running = asyncio.get_running_loop().create_task(_teardown(service))
    if was_killed():  # before it began: it gets to its first await
        running.cancel()
    while not running.done():
        try:
            await asyncio.wait([running])
        except asyncio.CancelledError:
            if was_killed():  # else a stop: it goes on
                running.cancel()
    running.result()  # raises the cancel that cut it short


async def _teardown(service: AsyncService) -> None:
    """Run teardown(), as _tearing_down(): a cancel that is not this task's own,
    out of something it waited for, is a failure as any other."""
    current = asyncio.current_task()
    assert current is not None  # in a coroutine
    with _tearing_down(service):
        try:
            await service.teardown()
        except asyncio.CancelledError as e:
            if current.cancelling():
                raise
            why = f"raised a cancel it was not given: {message_of(e)}"
            raise RunError(service.name, why) from e


@contextlib.contextmanager
def _setting_up(service: Service) -> Iterator[None]:
    """Around setup(): its failure as a SetupError, the service's own stop as
    it is."""
    try:
        yield
    except SetupError:
        raise
    except (Exception, asyncio.CancelledError) as e:
        stop = isinstance(e, (StoppedError, asyncio.CancelledError))
        if stop and service.stopping.is_set():
            raise  # a wait in there ended on the stop
        raise SetupError.of(service.name, e) from e


def _foreign_stop(service: Service, stop: StoppedError) -> RunError:
    """The failure a StoppedError out of a run never told to stop ends it
    with: another service's wait raised it, and the run let it through."""
    why = f"raised a stop it was not given: {message_of(stop)}"
    return RunError(service.name, why)


def _failed_check(
    service: Service, error: BaseException, ended: BaseException
) -> HealthCheckError:
    """The failure of a run stopped as its health check raised *error*, which
    ended on *ended*: logged, if it is more than the stop."""
    if not isinstance(ended, (StoppedError, asyncio.CancelledError)):
        extra = {"service": service.name, "exception": ended}
        service.lg.warning("run failed as it was stopped", extra=extra)
    return HealthCheckError(service.name, error)


def _unless_stopped(service: Service, result: Any) -> Any:
    """*result*, unless the run returned it after its stop: StoppedError then,
    however the stop came (the manager, a parent, the runtime)."""
    if service.stopping.is_set():
        raise StoppedError()
    return result


def _overrides(service: Service, method: str) -> bool:
    """True if *service* has a *method* of its own, not the base class's."""
    base = AsyncService if isinstance(service, AsyncService) else Service
    return getattr(type(service), method) is not getattr(base, method)


def _started(service: Service, facts: Facts, inbox: Chan[Any]) -> Watching | None:
    """setup() has returned: settle that the run started, and that it is
    healthy if it has no check of its own; with one, return the watch its
    monitor settles that by. StoppedError if it was stopped during setup()."""
    if service.stopping.is_set():  # a cancel absorbed by setup() too
        raise StoppedError()
    facts.started.settle(None)
    if _overrides(service, "is_healthy"):
        return watch(service, facts, inbox)
    facts.healthy.settle(Verdict(State.RUNNING, None, None))
    return None


# -- children -----------------------------------------------------------------------


class ChildSpawner:
    """What a run's Service.spawn() goes through: the manager takes the child
    in, and its task is spawned in a scope of the run's, which close() stops
    and waits for. The scope is made by the first spawn: a run that spawns
    nothing, as most do, costs none."""

    __slots__ = ("_closed", "_inbox", "_key", "_run", "_scope", "service")

    def __init__(self, service: Service, key: int, inbox: Chan[Any]) -> None:
        self.service = service  # the one whose run this is: no other spawns here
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
        refuse_on_a_loop("spawn")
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
            _, cancel = await _through_cancels(telling)
            if cancel is not None:
                raise cancel from e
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
        runs_as(child, task)
        # Not home: the run may be in a worker, its facts copies
        return Handle._of(self._inbox, facts, task, home=False)


def _off_token(fn: Callable[..., Any], *args: Any) -> Any:
    """*fn*(*args*) in an empty context: the calling task's stop does not end
    a wait in it."""
    return contextvars.Context().run(fn, *args)


async def _through_cancels(
    step: Coroutine[Any, Any, Any],
) -> tuple[Any, asyncio.CancelledError | None]:
    """Await *step* to its end, off the calling task's token and through every
    cancel of the caller; returns what it returned, and the last cancel, for
    the caller to raise. Raises what the step raised, or the cancel, caused by
    it: a stop cancels a run one time, and the run may go on after a failure."""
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
        except Exception:  # the step's own: raised below
            break
    if cancel is not None and running.exception() is not None:
        raise cancel from running.exception()
    return running.result(), cancel
