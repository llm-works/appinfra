# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Subprocess and IPC configuration builder."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Generic, Self, TypeVar

from ....runtime import Runtime
from ....runtime.chan.inbox import KeyOf
from ..config.ipc import IPCConfig

if TYPE_CHECKING:
    from .server import ServerBuilder

# The parent's concrete type, so done() on a subclass of ServerBuilder
# (the AppBuilder server scope) returns that subclass.
P = TypeVar("P", bound="ServerBuilder")


class SubprocessConfigurer(Generic[P]):
    """ServerBuilder's subprocess mode and IPC; done() returns to it.

    Example:
        server = (ServerBuilder(lg, "myapi")
            .subprocess.with_ipc().with_max_pending(200).done()
            .build())
        server.start_subprocess()
        for key, request in server.inbox:
            server.inbox.reply(key, handle(request))
    """

    def __init__(self, parent: P) -> None:
        """Configure *parent*'s subprocess."""
        self._parent: P = parent

    def _ipc(self) -> IPCConfig:
        """The parent's IPC config, made on the first IPC setting."""
        # Not before: ApiConfig.ipc None is a server without IPC
        if self._parent._api.ipc is None:
            self._parent._api.ipc = IPCConfig()
        return self._parent._api.ipc

    def with_ipc(self) -> Self:
        """Run the server in a subprocess, its routes' requests taken by
        server.inbox."""
        self._parent._ipc_enabled = True
        return self

    def with_runtime(self, runtime: Runtime) -> Self:
        """Run the subprocess on *runtime*, a started one the server's stop()
        leaves running; by default the server runs one of its own. Not for
        build_service(), whose service runs where it is spawned."""
        self._parent._runtime = runtime
        return self

    def with_log_file(self, path: str) -> Self:
        """Send the server's logs, stdout and stderr to *path*, if it runs in
        processes of its own; in the program's process this does nothing."""
        self._parent._api.log_file = path
        return self

    def with_response_timeout(self, timeout: float) -> Self:
        """Set the seconds a route waits for its reply (default 60)."""
        self._ipc().response_timeout = timeout
        return self

    def with_max_pending(self, max_pending: int) -> Self:
        """Set the requests in flight beyond which a route is refused (default 100)."""
        self._ipc().max_pending = max_pending
        return self

    def with_max_unread(self, size: int | None) -> Self:
        """Set the bytes of one answer a client may leave unread before the
        next value finds no room (default 16 MB, None: no limit)."""
        self._ipc().max_unread = size
        return self

    def with_reply_key(self, key: KeyOf) -> Self:
        """Key each request by *key(request)*, unique to each request: one the
        route makes, never one a client chose. By default server.inbox issues
        one per request."""
        self._parent._reply_key = key
        return self

    def with_health_reporting(self, enabled: bool = True) -> Self:
        """Report IPC health on /_health (the default)."""
        self._ipc().enable_health_reporting = enabled
        return self

    def with_config(self, config: IPCConfig) -> Self:
        """Set entire IPC config at once."""
        self._parent._api.ipc = replace(config)
        return self

    def done(self) -> P:
        """Return to the ServerBuilder."""
        return self._parent
