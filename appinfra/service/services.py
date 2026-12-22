# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: a set of services, and the task that manages them."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable
from typing import TypeVar

from ..runtime import (
    After,
    Chan,
    ChanClosedError,
    ChanRecv,
    ChanReply,
    Promise,
    Reduced,
    Scope,
    Spawner,
    StoppedError,
    StopSignal,
    Target,
    Task,
    TaskContext,
    TaskDone,
    select,
    this_task,
)
from .base import Service
from .config import Config
from .errors import NotReadyError
from .manager import manage
from .messages import Current, Forget, Launch, Message, Readiness, Remove, Spawned
from .restart import RestartPolicy
from .task import ServiceTask, spawn

T = TypeVar("T")


class Services(Task):
    """A set of services, and the task that supervises them: their starts in
    dependency order, readiness, restarts and stop. The services run in a
    scope of its own: cancel(), or a stop of the runtime, reaches them as it
    does any task's, and each finalizes after the services depending on it.

    Example (*rt* built with ``spawner=``, for the default SCHED target):
        services = Services.start(rt, Config())
        services.spawn(Api(lg)).wait_ready(10.0)
        services.cancel().join()
    """

    # Set on the handle as it is started
    _inbox: Chan[Message]
    _ends: Chan[TaskDone]
    _services: Scope[ServiceTask]  # made by the manager as it runs
    _target: Target
    _thread: list[int]  # the manager's, once it runs: its restarts' factories'

    @classmethod
    def start(
        cls,
        spawner: Spawner,
        config: Config,
        *,
        timeout: float | None = None,
        stop: StopSignal | None = None,
    ) -> Services:
        """Start the manager task on *spawner*, a Runtime as a rule; returns
        once it runs, which a full Pool or an unsettled After holds back.
        Not for an event loop's thread. Given up on, the task is cancelled.

        Raises:
            RuntimeError: On an event loop's thread, or if the task ended
                before it ran.
            TimeoutError: If it has not run within *timeout* seconds.
            StoppedError: If *stop* is set meanwhile.
        """
        if asyncio._get_running_loop() is not None:  # before a manager is left
            raise RuntimeError(
                "Services.start() waits for its manager to run: not for an "
                "event loop's thread"
            )
        inbox: Chan[Message] = Chan(None)
        ends: Chan[TaskDone] = Chan(None)
        up: Promise[Scope[ServiceTask] | None] = Promise()
        done: Chan[TaskDone] = Chan(None)
        thread: list[int] = []
        manager = Scope(spawner, task_type=cls).spawn(
            _manage,
            spawner,
            inbox,
            ends,
            up,
            thread,
            name="services",
            target=Target.LOCAL,
            done=done,
        )
        services = _scope_of(manager, up, done, timeout, stop)
        if services is None:
            raise RuntimeError("the Services ended before it started")
        manager._inbox, manager._ends, manager._thread = inbox, ends, thread
        manager._services, manager._target = services, config.target
        return manager

    def spawn(
        self,
        service: Service | Callable[[], Service],
        *,
        target: Target | None = None,
        restart: RestartPolicy | None = None,
    ) -> ServiceTask:
        """Spawn a service's first run, returned before it is ready. *service*
        is the service, or a factory called again for each restart; *target*
        and *restart* default to its attributes, then Config.target.

        Raises:
            RuntimeError: Once the Services has stopped.
        """
        launch = _launch_of(service, target, restart, self._target)
        try:
            task, msg = _launch(self._services, self._inbox, self._ends, launch)
        except StoppedError:  # the manager has cancelled the services' scope
            raise RuntimeError("the Services has stopped") from None
        try:
            self._inbox.post(msg)
        except ChanClosedError:  # the manager is stopping the services
            task.cancel()
            raise RuntimeError("the Services has stopped") from None
        return task

    def remove(self, name: str, *, timeout: float | None = None) -> ServiceTask | None:
        """End service *name* for good: its run cancelled as
        Task.cancel(*timeout*) does, and never restarted. The run, to join,
        or None."""
        if timeout is not None:
            Reduced(timeout)  # ValueError here, not in the manager
        return self._ask(name, lambda r: Remove(name, timeout, r), None, None)

    def current(
        self,
        name: str,
        *,
        after: ServiceTask | None = None,
        timeout: float | None = None,
        stop: StopSignal | None = None,
    ) -> ServiceTask | None:
        """The run of *name*, or the one after *after*, once spawned; None if
        none will be."""
        after_id = None if after is None else after.id
        return self._ask(name, lambda r: Current(name, after_id, r), timeout, stop)

    def wait_ready(
        self, name: str, timeout: float | None = None, *, stop: StopSignal | None = None
    ) -> ServiceTask:
        """Wait up to *timeout* seconds for service *name* to be ready,
        through its restarts; the task of the run that is.

        Raises:
            NotReadyError: If no run will be ready, caused by how the last ended.
            TimeoutError: If none is ready in time.
            StoppedError: If *stop* is set meanwhile.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        task = self.current(name, timeout=_left(deadline), stop=stop)
        while task is not None:
            try:
                task.wait_ready(_left(deadline), stop=stop)
                return task
            except NotReadyError as e:
                last = e
            task = self.current(name, after=task, timeout=_left(deadline), stop=stop)
            if task is None:
                raise last
        raise NotReadyError(name)

    def _ask(
        self,
        name: str,
        make: Callable[[ChanReply[Task | None]], Message],
        timeout: float | None,
        stop: StopSignal | None,
    ) -> ServiceTask | None:
        """The manager's answer to what *make* makes about *name*; None once
        it has stopped. RuntimeError from the manager's own thread."""
        if threading.get_ident() in self._thread:  # a factory: no one would answer
            raise RuntimeError("a restart factory cannot wait on its Services")
        replies: list[ChanReply[Task | None]] = []

        def made(reply: ChanReply[Task | None]) -> Message:
            replies.append(reply)
            return make(reply)

        try:
            task: Task | None = self._inbox.call(made, timeout, stop=stop)
        except ChanClosedError:
            return None
        except (TimeoutError, StoppedError):
            # Given up on: the manager drops what it holds for the answer
            with contextlib.suppress(ChanClosedError):
                self._inbox.post(Forget(name, replies[0]))
            raise
        assert task is None or isinstance(task, ServiceTask), "of the services"
        return task


def _launch(
    scope: Scope[ServiceTask],
    inbox: Chan[Message],
    ends: Chan[TaskDone],
    launch: Launch,
) -> tuple[ServiceTask, Spawned]:
    """Spawn a run of *launch*'s service, held by a gate; its task and Spawned."""
    service = launch.service
    depends_on = _depends_on(service)  # before the spawn: may raise
    go: Promise[None] = Promise()
    ready: Readiness = Promise()
    gate = After(scope, go)
    task = spawn(gate, service, ready, launch.target, inbox, ends)
    return task, Spawned(task.id, service.name, depends_on, go, ready, launch)


def _launch_of(
    service: Service | Callable[[], Service],
    target: Target | None,
    restart: RestartPolicy | None,
    default_target: Target,
) -> Launch:
    """The Launch of *service*, a service or its factory, as spawn() gives it."""
    if isinstance(service, Service):
        first, make = service, None
    else:
        first, make = service(), service
        if not isinstance(first, Service):
            raise TypeError(f"the factory made {first!r}, not a Service")
    policy = _or(restart, first.restart_policy)
    if not isinstance(policy, RestartPolicy | None):
        raise TypeError(f"restart must be a RestartPolicy, not {policy!r}")
    # The class's default over the Config's: the narrower says it
    placed = _or(target, _or(first.default_target, default_target))
    return Launch(first, placed, policy, make)


def _or(value: T | None, fallback: T) -> T:
    """*value*, or *fallback* if it is None."""
    return fallback if value is None else value


def _depends_on(service: Service) -> tuple[str, ...]:
    """*service*'s depends_on, checked: TypeError unless a sequence of names."""
    depends_on = service.depends_on
    if isinstance(depends_on, str | bytes):
        raise TypeError(f"depends_on must be a sequence of names, not {depends_on!r}")
    names = tuple(depends_on)
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"depends_on must hold names (str), got {name!r}")
    return names


def _left(deadline: float | None) -> float | None:
    """Seconds left until *deadline*, 0 once passed; None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _scope_of(
    manager: Task,
    up: Promise[Scope[ServiceTask] | None],
    done: Chan[TaskDone],
    timeout: float | None,
    stop: StopSignal | None,
) -> Scope[ServiceTask] | None:
    """The services' scope, which *manager* settles *up* with as it runs;
    None if *done* tells it ended first. TimeoutError, StoppedError as
    select(), *manager* then cancelled."""
    try:
        select(ChanRecv(up), ChanRecv(done), timeout=timeout, stop=stop)
    except BaseException:
        manager.cancel()  # given up on: not left to take a slot later
        raise
    # A no-op if it ran: then its scope, though it may have ended since
    up.settle(None)
    return up.wait(0)


def _own_scope(spawner: Spawner, me: TaskContext) -> Scope[ServiceTask]:
    """The services' scope, owned by the manager *me*, on *spawner* as the
    manager is: a Pool bounds them with it."""
    try:
        return Scope(spawner, owner=me, task_type=ServiceTask)
    except ValueError:  # a Scope is their parent already: through the manager
        return Scope(me, task_type=ServiceTask)


def _manage(
    spawner: Spawner,
    inbox: Chan[Message],
    ends: Chan[TaskDone],
    up: Promise[Scope[ServiceTask] | None],
    thread: list[int],
) -> None:
    """The manager task's function: the services run in a scope of its own,
    so a cancel that reaches it reaches them."""
    me = this_task()
    thread.append(threading.get_ident())
    with _own_scope(spawner, me) as services:
        up.settle(services)

        def respawn(launch: Launch) -> Spawned:
            """Spawn the next run of *launch*'s service."""
            return _launch(services, inbox, ends, launch)[1]

        try:
            manage(me.lg, inbox, ends, services, me.stop, respawn)
        finally:
            thread.clear()  # the id is another thread's once this one has ended
