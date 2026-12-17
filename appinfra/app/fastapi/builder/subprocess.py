# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Subprocess and IPC configuration builder."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Generic, Self, TypeVar

from ....runtime import Runtime
from ..config.ipc import IPCConfig
from ..runtime.inbox import KeyOf

if TYPE_CHECKING:
    from .server import ServerBuilder

# The parent's concrete type, so done() on a subclass of ServerBuilder
# (the AppBuilder server scope) returns that subclass.
P = TypeVar("P", bound="ServerBuilder")


class SubprocessConfigurer(Generic[P]):
    """
    Focused builder for subprocess and IPC configuration.

    Follows appinfra configurer pattern:
    - with_*() methods return self for chaining
    - done() returns parent builder

    Calling with_ipc() enables subprocess mode. Without it,
    the server runs uvicorn directly in the current process.

    Example:
        server = (ServerBuilder(lg, "myapi")
            .subprocess
                .with_ipc()
                .with_log_file("/var/log/api.log")
                .with_auto_restart(True).with_max_restarts(10)
                .done()
            .build())
        server.start_subprocess()  # Non-blocking
        for key, request in server.inbox:
            server.inbox.reply(key, handle(request))
    """

    def __init__(self, parent: P) -> None:
        """
        Initialize configurer.

        Args:
            parent: Parent ServerBuilder instance
        """
        self._parent: P = parent

    def _ipc(self) -> IPCConfig:
        """The parent's IPC config, created on the first IPC setting.

        Lazy so that merely opening the facet leaves ``ApiConfig.ipc`` at
        ``None``, the documented value for a server without IPC.
        """
        if self._parent._api.ipc is None:
            self._parent._api.ipc = IPCConfig()
        return self._parent._api.ipc

    def with_ipc(self) -> Self:
        """
        Enable subprocess mode with Chan-based IPC.

        The subprocess's routes send their requests to this process, where
        the built server's ``inbox`` takes them and replies to each.

        Returns:
            Self for method chaining
        """
        self._parent._ipc_enabled = True
        return self

    def with_runtime(self, runtime: Runtime) -> Self:
        """Run the server's subprocess as a process task of *runtime*, a
        started Runtime the application owns; the server's stop() ends the
        task and leaves the runtime running. Without one, the server runs a
        runtime of its own.

        Returns:
            Self for method chaining
        """
        self._parent._runtime = runtime
        return self

    def with_log_file(self, path: str) -> Self:
        """
        Isolate subprocess logs to file.

        When set, all subprocess logging and stdout/stderr
        are redirected to this file.

        Args:
            path: Path to log file

        Returns:
            Self for method chaining
        """
        self._parent._api.log_file = path
        return self

    def with_response_timeout(self, timeout: float) -> Self:
        """
        Set default response timeout.

        Args:
            timeout: Timeout in seconds (default: 60.0)

        Returns:
            Self for method chaining
        """
        self._ipc().response_timeout = timeout
        return self

    def with_max_pending(self, max_pending: int) -> Self:
        """
        Set max pending requests before rejection.

        Prevents unbounded memory growth under load.

        Args:
            max_pending: Maximum pending requests (default: 100)

        Returns:
            Self for method chaining
        """
        self._ipc().max_pending = max_pending
        return self

    def with_reply_capacity(self, capacity: int | None) -> Self:
        """
        Set the capacity of each stream's reply Chan.

        Args:
            capacity: Values a stream's reply Chan holds unread (default:
                64); None = unbounded. server.inbox keeps what does not fit.

        Returns:
            Self for method chaining
        """
        self._ipc().reply_capacity = capacity
        return self

    def with_reply_key(self, key: KeyOf) -> Self:
        """
        Set what server.inbox keys each request by, to reply to it by a key
        the request carries; without it the inbox issues one per request.

        Args:
            key: Gives a request's key, e.g. ``lambda request: request.id``.
                It must be unique to each request: one the route makes, such
                as a uuid4, never one a client chose.

        Returns:
            Self for method chaining
        """
        self._parent._reply_key = key
        return self

    def with_health_reporting(self, enabled: bool = True) -> Self:
        """
        Enable/disable IPC health reporting in health endpoint.

        Args:
            enabled: Whether to include IPC stats in /_health

        Returns:
            Self for method chaining
        """
        self._ipc().enable_health_reporting = enabled
        return self

    def with_auto_restart(self, enabled: bool = True) -> Self:
        """Restart the subprocess when it crashes (the default).

        The delay and the attempt limit are separate settings, so toggling
        this leaves them as configured.
        """
        self._parent._api.auto_restart = enabled
        return self

    def with_restart_delay(self, seconds: float) -> Self:
        """Seconds to wait before a restart."""
        self._parent._api.restart_delay = seconds
        return self

    def with_max_restarts(self, count: int) -> Self:
        """Restarts in a row before giving up, counted again once a run
        serves; 0 means unlimited."""
        self._parent._api.max_restarts = count
        return self

    def with_start_timeout(self, seconds: float) -> Self:
        """Seconds each run has to serve, else it is stopped and counts as a
        failure."""
        self._parent._api.start_timeout = seconds
        return self

    def with_config(self, config: IPCConfig) -> Self:
        """Set entire IPC config at once."""
        self._parent._api.ipc = replace(config)
        return self

    def done(self) -> P:
        """
        Finish subprocess configuration and return to parent builder.

        Returns:
            Parent ServerBuilder instance for continued chaining
        """
        return self._parent
