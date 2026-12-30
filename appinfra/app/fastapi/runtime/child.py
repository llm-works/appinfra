# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn as a service: on a thread, or in a process of its own."""

from __future__ import annotations

import contextlib
import socket
import time
from threading import current_thread, main_thread
from typing import Any

from ....runtime import (
    Chan,
    ChanClosedError,
    Inbox,
    StoppedError,
    Target,
    this_task,
)
from ....service import RestartPolicy, Service
from ..config.api import ApiConfig
from ..errors import ConfigError, StartError
from .app import Child, Step, build_app, check_telemetry
from .ipc import IPCChannel
from .logging import add_uvicorn_handlers, setup_subprocess_logging

# A run of a server's subprocess: the server's start, the run's task id
Run = tuple[int, int]

# The addresses a run serves on, (ip, port) per socket: on port 0, a host that
# resolves to several addresses gets a port of its own for each
Bound = tuple[tuple[str, int], ...]


class Uvicorn(Service):
    """uvicorn serving the app *steps* build, ready once it serves: in a process
    of its own, whose routes send requests to *inbox*, or with None on a thread
    of this one. ServerBuilder.build_service() makes it."""

    announces_ready = True

    def __init__(
        self,
        name: str,
        steps: list[Step],
        config: ApiConfig,
        inbox: Inbox | None,
        depends_on: tuple[str, ...],
    ) -> None:
        self._name, self.depends_on = name, depends_on
        self._steps, self._config = steps, config
        self._inbox = inbox
        self._client = None if inbox is None else inbox.client()
        self.default_target = Target.LOCAL if inbox is None else Target.ISOLATED
        self.restart_policy = _restart_policy(config)

    def __getstate__(self) -> dict[str, Any]:
        """The subprocess's copy has a client, not the inbox."""
        return self.__dict__ | {"_inbox": None}

    @property
    def name(self) -> str:
        return self._name

    @property
    def inbox(self) -> Inbox | None:
        """The requests of the subprocess's routes, each with a key to reply
        by; None without IPC. It outlives a restart."""
        return self._inbox

    def setup(self) -> None:
        """Take the logger of the run's task: a logger is not sent across."""
        # Its logging replaces the process's, so it needs one to itself: only
        # there a service runs on the main thread
        if self._client is not None and current_thread() is not main_thread():
            raise ConfigError("a server with IPC runs in a process of its own")
        self._lg = this_task().lg

    def run(self) -> None:
        """Serve until stopped; StartError if uvicorn does not start,
        StartTimeoutError if it is not serving within start_timeout."""
        from .watched_server import WatchedServer

        # App build included
        deadline = time.monotonic() + self._config.start_timeout
        server = WatchedServer(
            self._uvicorn_config(), self.stopping, self._serving, deadline
        )
        sockets = self._listeners()
        try:
            server.run(sockets=sockets)
        except SystemExit as e:  # it would end the program waiting for the run
            error = RuntimeError if server.started else StartError
            raise error(f"{self._name}: exited with status {e.code}") from e
        finally:
            for sock in sockets or ():
                sock.close()

    def _listeners(self) -> list[socket.socket] | None:
        """The sockets to serve on; None: uvicorn opens its own."""
        return None

    def _uvicorn_config(self) -> Any:
        """The uvicorn.Config of a run, its app built here."""
        import uvicorn

        from .server import _build_uvicorn_log_config

        config, log_config = self._config, None
        ipc = None if self._client is None else IPCChannel(self._client)
        # On its main thread the process is the run's own: see setup()
        to_file = bool(config.log_file) and current_thread() is main_thread()
        if ipc is None and not to_file:  # its logging is the program's
            add_uvicorn_handlers()
        else:
            setup_subprocess_logging(config.log_file, config.uvicorn.log_level)
            log_config = _build_uvicorn_log_config(config)
        return uvicorn.Config(
            build_app(config, self._steps, Child(ipc, self._lg)),
            host=config.host,
            port=config.port,
            log_config=log_config,
            **config.uvicorn.to_uvicorn_kwargs(),
        )

    async def _serving(self, bound: Bound) -> None:
        """Announce the run ready, on the addresses *bound*."""
        self.ready()


class ServerRun(Uvicorn):
    """What a Server runs: Uvicorn that sends its run, *start* and the task id,
    and the addresses it serves on, on *ports*."""

    def __init__(
        self,
        name: str,
        steps: list[Step],
        config: ApiConfig,
        inbox: Inbox,
        ports: Chan[tuple[Run, Bound]],
        start: int,
    ) -> None:
        super().__init__(name, steps, config, inbox, ())
        self._ports = ports
        self._start = start  # the server's start whose runs these are

    async def _serving(self, bound: Bound) -> None:
        """Report the addresses *bound*, then announce the run ready."""
        # A stop now, or the parent's death, is seen again by the next tick
        with contextlib.suppress(StoppedError, ChanClosedError):
            await self._ports.asend(
                ((self._start, this_task().id), bound), stop=self.stopping
            )
        self.ready()


def _restart_policy(config: ApiConfig) -> RestartPolicy | None:
    """The configured restarts; max_restarts 0 is no limit."""
    if not config.auto_restart:
        return None
    delay, limit = config.restart_delay, config.max_restarts or None
    try:
        return RestartPolicy(
            max_restarts=limit, delay=delay, backoff=1.0, max_delay=delay
        )
    except ValueError as e:
        raise ConfigError(str(e)) from e


def check_config(config: ApiConfig) -> None:
    """Raise ConfigError for a config a server cannot run: a port outside
    0-65535, no host, fewer workers than 1, a telemetry the installed FastAPI
    cannot take, or a start_timeout of 0 or less."""
    check_telemetry(config)
    if config.port < 0 or config.port > 65535:
        raise ConfigError(f"Invalid port: {config.port}")
    if not config.host:
        raise ConfigError("Host is required")
    workers = config.uvicorn.workers
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ConfigError(f"uvicorn workers must be 1 or more, not {workers!r}")
    if not config.start_timeout > 0:  # NaN too
        raise ConfigError(
            f"start_timeout must be more than 0, not {config.start_timeout}"
        )
