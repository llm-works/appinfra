# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The server's subprocess: uvicorn, run as a process task until it is stopped."""

from __future__ import annotations

from typing import Any

from ....runtime import Chan, this_task
from ..config.api import ApiConfig
from ..errors import ConfigError
from .adapter import FastAPIAdapter, check_telemetry
from .ipc import IPCChannel


def serve(
    name: str,
    adapter: FastAPIAdapter,
    config: ApiConfig,
    requests: Chan[Any] | None,
    events: Chan[Any],
    run: int,
) -> None:
    """Run uvicorn until the task is stopped, sending the port it bound on
    *events* once it serves; the routes reach the parent over *requests*,
    their requests stamped with *run*.

    Raises:
        RuntimeError: If uvicorn exits or fails to start.
    """
    from .logging import setup_subprocess_logging
    from .watched_server import WatchedServer

    setup_subprocess_logging(config.log_file, log_level=config.uvicorn.log_level)
    adapter.inject_subprocess_logger(this_task().lg)
    ipc = (
        None
        if requests is None or config.ipc is None
        else IPCChannel(requests, config.ipc, run)
    )
    app = adapter.build(ipc_channel=ipc)
    server = WatchedServer(uvicorn_config(app, config), this_task().stop, events)
    try:
        server.run()
    except KeyboardInterrupt:
        # uvicorn shuts down on SIGINT, then raises it again: an interrupt
        # asked the server to end, it did not crash
        return
    except SystemExit as e:  # uvicorn's exit on a failed startup, a bind say
        raise RuntimeError(f"{name}: uvicorn exited with status {e.code}") from None
    if not server.started:
        raise RuntimeError(f"{name}: uvicorn did not start")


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
            For a negative IPC reply_capacity.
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
