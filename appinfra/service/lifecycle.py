# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service's lifecycle as the task its spawner runs: setup(), run(), teardown();
and the children its run spawns, as child tasks of that task."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
from collections.abc import Callable, Iterator
from typing import Any

from ..runtime import Chan, Scope, StoppedError, this_task
from .base import _SPAWNER, AsyncService, Service
from .errors import RunError, SetupError
from .handles import Handle
from .messages import Op, aask, ask, atell, task_name, tell
from .monitor import unwatch, watch
from .state import State


def run_sync(service: Service, key: int, inbox: Chan[Any], gated: bool = False) -> Any:
    """The lifecycle on a thread; returns what run() returned. *gated*, it
    begins once the manager says its dependencies run."""
    service.stopping = this_task().token
    if gated:
        ask(inbox, Op.GO, key)
    tell(inbox, Op.MOVED, key, State.STARTING)
    _setup(service)
    try:
        if service.stopping.is_set():  # stopped during setup(): it never runs
            raise StoppedError()
        if _up_now(service, key, inbox):
            tell(inbox, Op.MOVED, key, State.RUNNING)
        # Leaving the scope stops the children and waits for each: before teardown
        with (
            Scope(this_task()) as scope,
            _spawning(ChildSpawner(key, inbox, scope)),
            _stops_given(service),
        ):
            return _unless_stopped(service, service.run())
    finally:
        _unwatch(service)
        service.teardown()


async def run_async(
    service: AsyncService, key: int, inbox: Chan[Any], gated: bool = False
) -> Any:
    """The lifecycle on an event loop, setup() and teardown() on threads;
    *gated* as run_sync()."""
    service.stopping = this_task().token
    if gated:
        await aask(inbox, Op.GO, key)
    await atell(inbox, Op.MOVED, key, State.STARTING)  # a proxy's send() would block
    await _off_loop(_setup, service)
    try:
        if service.stopping.is_set():  # a cancel absorbed by setup(): it never runs
            raise StoppedError()
        if _up_now(service, key, inbox):
            await atell(inbox, Op.MOVED, key, State.RUNNING)
        # As run_sync(); a cancel of the run is raised once the children ended
        async with Scope(this_task()) as scope:
            with _spawning(ChildSpawner(key, inbox, scope)), _stops_given(service):
                return _unless_stopped(service, await service.run())
    finally:
        _unwatch(service)  # an unbounded send: never waits on the loop
        await _off_loop(service.teardown)


def _setup(service: Service) -> None:
    """Run setup(); its failure as a SetupError."""
    try:
        service.setup()
    except SetupError:
        raise
    except Exception as e:
        raise SetupError.of(service.name, e) from e


@contextlib.contextmanager
def _stops_given(service: Service) -> Iterator[None]:
    """Let a StoppedError out of the run only once the run was told to stop:
    one from another service's wait, let through, fails the run."""
    try:
        yield
    except StoppedError as e:
        if service.stopping.is_set():
            raise
        raise RunError(service.name, f"raised a stop it was not given: {e}") from e


def _unless_stopped(service: Service, result: Any) -> Any:
    """*result*, unless the run returned it after its stop: StoppedError then,
    however the stop came (the manager, a parent, the runtime)."""
    if service.stopping.is_set():
        raise StoppedError()
    return result


def _checks_health(service: Service) -> bool:
    """True if *service* has a health check of its own."""
    return type(service).is_healthy is not Service.is_healthy


def _up_now(service: Service, key: int, inbox: Chan[Any]) -> bool:
    """True if the service is up at once; else the process's monitor probes it
    and reports it up."""
    if not _checks_health(service):
        return True
    watch(service, key, inbox)
    return False


def _unwatch(service: Service) -> None:
    """Have the monitor drop *service*, if it may probe it: the run has ended."""
    if _checks_health(service):
        unwatch(service)


# -- children -----------------------------------------------------------------------


class ChildSpawner:
    """What a run's Service.spawn() goes through: the manager takes the child
    in, and its task is spawned in the run's *scope*, which stops it with the
    run and waits for it before the run's teardown."""

    def __init__(self, key: int, inbox: Chan[Any], scope: Scope) -> None:
        self._key = key
        self._inbox = inbox
        self._scope = scope
        self._stopping = this_task().token

    def spawn(self, parent: Service, child: Service, isolate: bool) -> Handle:
        """Have the manager take *child* in, then start its task."""
        if _on_a_loop():
            raise RuntimeError(
                "spawn() would block the event loop; await aspawn() there"
            )
        self._check(isolate)
        key = ask(self._inbox, Op.ADMIT, self._key, child)
        try:
            return self._start(child, key)
        except Exception as e:
            tell(self._inbox, Op.UNSPAWNED, key, e)
            raise

    async def aspawn(self, parent: Service, child: Service, isolate: bool) -> Handle:
        """spawn(), awaited on the event loop."""
        self._check(isolate)
        key = await aask(self._inbox, Op.ADMIT, self._key, child)
        try:
            return self._start(child, key)
        except Exception as e:
            await atell(self._inbox, Op.UNSPAWNED, key, e)
            raise

    def _check(self, isolate: bool) -> None:
        """Refuse a spawn this run cannot make."""
        if isolate:
            raise NotImplementedError("an isolated child is not supported yet")
        if self._stopping.is_set():
            raise StoppedError("the run is told to stop")

    def _start(self, child: Service, key: int) -> Handle:
        """Spawn *child*'s lifecycle as a child task of the run."""
        job = run_async if isinstance(child, AsyncService) else run_sync
        name = task_name(child.name, key)
        gated = bool(child.depends_on)  # it asks the manager when to begin
        task = self._scope.spawn(
            job, child, key, self._inbox, gated, name=name, done=self._inbox
        )
        return Handle(self._inbox, key, child.name, task, None)


def _on_a_loop() -> bool:
    """True if the caller runs on an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@contextlib.contextmanager
def _spawning(spawner: ChildSpawner) -> Iterator[None]:
    """Let the run spawn children through *spawner* while it runs."""
    reset = _SPAWNER.set(spawner)
    try:
        yield
    finally:
        _SPAWNER.reset(reset)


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
