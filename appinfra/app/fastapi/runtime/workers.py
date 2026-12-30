# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Several uvicorn workers on one port, as services of their own."""

from __future__ import annotations

import asyncio
import math
import socket
from dataclasses import replace

from ....net.address import ip_of
from ....runtime import Inbox, Target, TaskProcess, this_task
from ....service import NotReadyError, Service, Services, ServiceTask
from ..config.api import ApiConfig
from ..errors import StartError
from .app import Step
from .child import Bound, Uvicorn, _restart_policy


class Workers(Service):
    """A server's uvicorn workers, each a service of its own, on one port that
    this one opens: ready once all serve, ended once none is left.
    ServerBuilder.build_service() makes it."""

    announces_ready = True
    default_target = Target.LOCAL

    def __init__(
        self,
        name: str,
        steps: list[Step],
        config: ApiConfig,
        inbox: Inbox | None,
        depends_on: tuple[str, ...],
        target: Target,
    ) -> None:
        """Set up the workers, to run at *target*: each in a process of its
        own (ISOLATED), or on a thread of this one (LOCAL)."""
        self._name, self.depends_on = name, depends_on
        self._steps, self._config = steps, config
        self._inbox, self._target = inbox, target
        self._names = [f"{name}-{i + 1}" for i in range(config.uvicorn.workers)]
        self.restart_policy = _restart_policy(config)
        self._services: Services | None = None  # the current run's, or the last's
        self._bound: Bound = ()

    @property
    def name(self) -> str:
        return self._name

    @property
    def inbox(self) -> Inbox | None:
        """The requests of all the workers' routes, each with a key to reply
        by; None without IPC. It outlives a restart."""
        return self._inbox

    @property
    def bound(self) -> Bound:
        """The (ip, port) of each socket the workers share; empty unless they
        serve."""
        return self._bound

    @property
    def processes(self) -> list[TaskProcess]:
        """The processes of the workers running now."""
        tasks = () if self._services is None else self._services.tasks
        return [task.process for task in tasks if task.process is not None]

    def run(self) -> None:
        """Serve until stopped, or until every worker has ended for good: then
        raise the failure of one, if any failed."""
        sockets = _open(self._config)
        try:
            services = self._services = Services.start(this_task())
            try:
                runs = self._start(services, sockets)
                names = [sock.getsockname() for sock in sockets]
                self._bound = tuple((ip_of(n), int(n[1])) for n in names)
                self.ready()
                failure = self._outlast(services, runs)
            finally:
                self._bound = ()
                # After a cancel its time stands, the earlier; a retire() sets none
                services.cancel(math.inf if self.stopping.is_set() else None)
                services.join()
        finally:
            for sock in sockets:
                sock.close()
        if failure is not None:
            self.retire()  # each worker had its restarts
            raise failure

    def _start(
        self, services: Services, sockets: list[socket.socket]
    ) -> list[ServiceTask]:
        """Spawn the workers; their first runs, once all serve. Raises what
        ended one that did not."""
        runs = []
        for name in self._names:
            worker = _Worker(name, self._steps, self._config, self._inbox, sockets)
            runs.append(services.spawn(worker, target=self._target))
        for run in runs:
            try:
                run.wait_ready(stop=self.stopping)  # each has its start_timeout
            except NotReadyError as e:
                raise e.__cause__ or e from None
        return runs

    def _outlast(
        self, services: Services, runs: list[ServiceTask]
    ) -> BaseException | None:
        """Wait until no worker is left; the failure of one of them, if any."""
        failure: BaseException | None = None
        for name, run in zip(self._names, runs, strict=True):
            while after := services.current(name, after=run, stop=self.stopping):
                run = after
            run.join(stop=self.stopping)
            try:
                run.wait()
            except Exception as e:
                failure = e
        return failure


class _Worker(Uvicorn):
    """One of the workers: Uvicorn on the sockets they share."""

    def __init__(
        self,
        name: str,
        steps: list[Step],
        config: ApiConfig,
        inbox: Inbox | None,
        sockets: list[socket.socket],
    ) -> None:
        super().__init__(name, steps, config, inbox, ())
        self._sockets = sockets
        if self.restart_policy is not None:
            # uvicorn ends cleanly at limit_max_requests, to be replaced
            self.restart_policy = replace(self.restart_policy, on="always")

    def _listeners(self) -> list[socket.socket]:
        """Its own handles of the sockets: uvicorn closes those it is given."""
        for sock in self._sockets:  # else dup() makes the one all share block
            sock.setblocking(False)
        return [sock.dup() for sock in self._sockets]


def _open(config: ApiConfig) -> list[socket.socket]:
    """The sockets uvicorn would open by *config*, bound, not listening yet."""
    try:
        return asyncio.run(_bind(config.host, config.port))
    except OSError as e:
        at = f"{config.host}:{config.port}"
        raise StartError(f"uvicorn did not start on {at}: {e!r}") from e


async def _bind(host: str, port: int) -> list[socket.socket]:
    """A socket for each address of *host*, bound as an event loop's server
    binds them."""
    loop = asyncio.get_running_loop()
    server = await loop.create_server(asyncio.Protocol, host, port, start_serving=False)
    try:
        return [sock.dup() for sock in server.sockets]
    finally:
        server.close()
