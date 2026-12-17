# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The server's subprocess: uvicorn as a service in a process of its own."""

from __future__ import annotations

import contextlib
from typing import Any

from ....runtime import Chan, ChanClosedError, StoppedError, Target, this_task
from ....service import Service
from ..config.api import ApiConfig
from ..errors import ConfigError
from .app import Child, Step, build_app, check_telemetry
from .ipc import IPCChannel, Run


class Uvicorn(Service):
    """uvicorn serving the app *steps* build until stopped: ready once it
    serves, the run and the port it bound sent on *ports* first. The routes
    reach the parent over *requests*, their requests stamped with the run:
    the server's *start* and the run's task id."""

    announces_ready = True
    default_target = Target.ISOLATED

    def __init__(
        self,
        name: str,
        steps: list[Step],
        config: ApiConfig,
        requests: Chan[Any] | None,
        ports: Chan[tuple[Run, int]],
        start: int,
    ) -> None:
        self._name = name
        self._steps, self._config = steps, config
        self._requests, self._ports = requests, ports
        self._start = start  # the server's start whose runs these are

    @property
    def name(self) -> str:
        return self._name

    def setup(self) -> None:
        """Take the logger of the run's task: a logger is not sent across."""
        self._lg = this_task().lg

    def run(self) -> None:
        """Serve until stopped.

        Raises:
            RuntimeError: If uvicorn exits or fails to start.
        """
        from .logging import setup_subprocess_logging
        from .watched_server import WatchedServer

        config = self._config
        setup_subprocess_logging(config.log_file, log_level=config.uvicorn.log_level)
        ipc = (
            None
            if self._requests is None or config.ipc is None
            else IPCChannel(self._requests, config.ipc, (self._start, this_task().id))
        )
        app = build_app(config, self._steps, Child(ipc, self._lg))
        server = WatchedServer(
            uvicorn_config(app, config), self.stopping, self._serving
        )
        try:
            server.run()
        except KeyboardInterrupt:
            # uvicorn shuts down on SIGINT, then raises it again: an interrupt
            # asked the server to end, it did not crash
            return
        except SystemExit as e:  # uvicorn's exit on a failed startup, a bind say
            raise RuntimeError(
                f"{self._name}: uvicorn exited with status {e.code}"
            ) from None
        if not server.started:
            raise RuntimeError(f"{self._name}: uvicorn did not start")

    async def _serving(self, port: int) -> None:
        """Report *port*, then announce the run ready."""
        # A stop now, or the parent's death, is seen again by the next tick
        with contextlib.suppress(StoppedError, ChanClosedError):
            await self._ports.asend(
                ((self._start, this_task().id), port), stop=self.stopping
            )
        self.ready()


def uvicorn_config(app: Any, config: ApiConfig) -> Any:
    """The uvicorn.Config *config* gives, for *app*."""
    import uvicorn

    from .server import _build_uvicorn_log_config

    kwargs = config.uvicorn.to_uvicorn_kwargs()
    kwargs["log_config"] = _build_uvicorn_log_config(config)
    return uvicorn.Config(app, host=config.host, port=config.port, **kwargs)


def check_config(config: ApiConfig) -> None:
    """Refuse a configuration uvicorn cannot run with in a subprocess.

    Raises:
        ConfigError: For a port outside 0-65535, no host, or more than one
            worker: uvicorn's multi-worker mode needs the app as an import
            string, and the subprocess is given the built app object. For a
            telemetry the installed FastAPI cannot take (check_telemetry()).
            For a negative IPC reply_capacity, or a start_timeout of 0 or less.
    """
    check_telemetry(config)
    if config.port < 0 or config.port > 65535:
        raise ConfigError(f"Invalid port: {config.port}")
    if not config.host:
        raise ConfigError("Host is required")
    if config.uvicorn.workers != 1:
        raise ConfigError("uvicorn workers must be 1 in subprocess mode")
    capacity = config.ipc.reply_capacity if config.ipc is not None else None
    if capacity is not None and capacity < 0:
        raise ConfigError(f"reply_capacity must be 0 or more, or None, not {capacity}")
    if not config.start_timeout > 0:  # NaN too
        raise ConfigError(
            f"start_timeout must be more than 0, not {config.start_timeout}"
        )
