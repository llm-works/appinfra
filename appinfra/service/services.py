# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services: a manager of services on a runtime it is given."""

from __future__ import annotations

import atexit
import time
from types import TracebackType
from typing import Any

from ..log import Logger
from ..runtime import Chan, NotRunningError, Runtime, Scheduler, Spawner, Task
from .base import Service
from .handles import Handle, check_timeout
from .manager import Manager
from .messages import Op, Record, aask, ask
from .monitor import DEFAULT_HEALTH, HealthConfig


class Services:
    """Runs services on *on*, a spawner, each as one task; the manager is one more,
    on *rt*. Leaving its ``with`` block stops them, last started first.

    A health check (is_healthy()) is probed by a monitor of these services, as
    *health* says. A Scheduler given as *on* needs hooks=WorkerHooks(health)
    instead, which starts one in each of its workers: *health* is refused there.
    """

    def __init__(
        self,
        lg: Logger,
        rt: Runtime,
        on: Spawner,
        stop_timeout: float,
        *,
        health: HealthConfig = DEFAULT_HEALTH,
    ) -> None:
        check_timeout(stop_timeout)
        if isinstance(on, Scheduler) and health != DEFAULT_HEALTH:
            raise ValueError(
                "health is set where the services run: on a Scheduler, by its "
                "hooks, WorkerHooks(health)"
            )
        self._lg = lg
        self._stop_timeout = stop_timeout
        self._inbox: Chan[Any] = Chan(None)
        manager = Manager(lg, on, self._inbox, health)
        self._task: Task = rt.spawn(manager.run, name="services")
        # Registered after the runtime's own hook, so run before it: the
        # services stop in order before the runtime stops every task at once
        atexit.register(self.close)

    def spawn(self, service: Service) -> Handle:
        """Run *service*, started once its dependencies run.

        Raises:
            NotRunningError: Once the services are stopping.
            ValueError: If its name is in use.
            CycleError: If its dependencies lead back to it.
        """
        record = self._ask(Op.SPAWN, service)
        return _handle(self._inbox, record)

    async def aspawn(self, service: Service) -> Handle:
        """spawn(), awaited."""
        record = await self._aask(Op.SPAWN, service)
        return _handle(self._inbox, record)

    def _ask(self, op: Op, *args: Any) -> Any:
        """ask() the manager, unless it ended without closing its inbox."""
        self._close_if_ended()
        return ask(self._inbox, op, *args)

    async def _aask(self, op: Op, *args: Any) -> Any:
        """_ask(), awaited."""
        self._close_if_ended()
        return await aask(self._inbox, op, *args)

    def _close_if_ended(self) -> None:
        """A manager stopped before its first step ended with its inbox open:
        it is closed here, so a request is refused, not left waiting."""
        if not self._task.alive():
            self._inbox.close()

    def ready(self, *handles: Handle, timeout: float | None = None) -> None:
        """Wait until every one of *handles* has come up, *timeout* seconds in all;
        raises as Handle.ready()."""
        check_timeout(timeout)
        deadline = _deadline(timeout)
        for handle in handles:
            handle.ready(_left(deadline))

    async def aready(self, *handles: Handle, timeout: float | None = None) -> None:
        """ready(), awaited."""
        check_timeout(timeout)
        deadline = _deadline(timeout)
        for handle in handles:
            await handle.aready(_left(deadline))

    def close(self) -> None:
        """Stop every service, last started first; wait for the manager to end.

        Raises:
            RuntimeError: On an event loop's thread, before anything is stopped.
        """
        try:
            self._ask(Op.SHUTDOWN, self._stop_timeout)
        except NotRunningError:
            atexit.unregister(self.close)
            return  # closed already
        # Once the shutdown was taken: a refused call leaves the stop at exit
        atexit.unregister(self.close)
        self._task.join()

    async def aclose(self) -> None:
        """close(), awaited."""
        try:
            await self._aask(Op.SHUTDOWN, self._stop_timeout)
        except NotRunningError:
            atexit.unregister(self.close)
            return
        atexit.unregister(self.close)
        await self._task.ajoin()

    def __enter__(self) -> Services:
        return self

    async def __aenter__(self) -> Services:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc is None:
            await self.aclose()
            return
        try:
            await self.aclose()
        except Exception as e:  # the block's error is the one raised
            self._lg.warning("services close failed", extra={"exception": e})

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc is None:
            self.close()
            return
        try:
            self.close()
        except Exception as e:  # the block's error is the one raised
            self._lg.warning("services close failed", extra={"exception": e})


def _handle(inbox: Chan[Any], record: Record) -> Handle:
    """The handle of a service the manager took in, as its record."""
    return Handle._of(
        inbox, record.key, record.name, None, record, record.up, record.ended
    )


def _deadline(timeout: float | None) -> float | None:
    """When a wait of *timeout* seconds from now runs out; None if it has no bound."""
    return None if timeout is None else time.monotonic() + timeout


def _left(deadline: float | None) -> float | None:
    """The seconds left until *deadline*, none below zero; None if it has no bound."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
