# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Uvicorn configuration builder."""

from __future__ import annotations

from dataclasses import fields, replace
from typing import TYPE_CHECKING, Generic, Self, TypedDict, TypeVar, Unpack

from ....runtime import Target
from ..config.uvicorn import UvicornConfig
from ..errors import ConfigError

if TYPE_CHECKING:
    from .server import ServerBuilder

# The parent's concrete type, so done() on a subclass of ServerBuilder
# (the AppBuilder server scope) returns that subclass.
P = TypeVar("P", bound="ServerBuilder")


class UvicornFields(TypedDict, total=False):
    """Keyword form of the uvicorn block; keys mirror ``UvicornConfig``."""

    workers: int
    timeout_keep_alive: int
    timeout_graceful_shutdown: int | None
    limit_concurrency: int | None
    limit_max_requests: int | None
    backlog: int
    log_level: str
    access_log: bool
    ssl_keyfile: str | None
    ssl_certfile: str | None


_UVICORN_KEYS = frozenset(f.name for f in fields(UvicornConfig))


class UvicornConfigurer(Generic[P]):
    """ServerBuilder's uvicorn settings; done(), or a call with keywords,
    returns to it."""

    def __init__(self, parent: P) -> None:
        """Configure *parent*'s uvicorn."""
        self._parent: P = parent
        self._config = parent._api.uvicorn  # the parent's, mutated in place

    def with_workers(self, workers: int, target: Target = Target.ISOLATED) -> Self:
        """Set the number of uvicorn workers that share the port. Two or more
        run each in a process of its own, as uvicorn's do, or with Target.LOCAL
        on threads of this one; a single one where the server does without."""
        if target not in (Target.ISOLATED, Target.LOCAL):
            raise ConfigError(f"workers run isolated or local, not {target.value}")
        self._config.workers = workers
        self._parent._workers_target = target
        return self

    def with_timeout_keep_alive(self, timeout: int) -> Self:
        """Set keep-alive timeout in seconds."""
        self._config.timeout_keep_alive = timeout
        return self

    def with_timeout_graceful_shutdown(self, timeout: int | None) -> Self:
        """Set the seconds open requests have as uvicorn shuts down; None: no limit."""
        self._config.timeout_graceful_shutdown = timeout
        return self

    def with_limit_concurrency(self, limit: int) -> Self:
        """Set max concurrent connections."""
        self._config.limit_concurrency = limit
        return self

    def with_limit_max_requests(self, limit: int) -> Self:
        """Set max requests per worker before restart."""
        self._config.limit_max_requests = limit
        return self

    def with_backlog(self, backlog: int) -> Self:
        """Set socket backlog size."""
        self._config.backlog = backlog
        return self

    def with_log_level(self, level: str) -> Self:
        """Set uvicorn log level (debug, info, warning, error, critical)."""
        self._config.log_level = level
        return self

    def with_access_log(self, enabled: bool = True) -> Self:
        """Enable/disable access logging."""
        self._config.access_log = enabled
        return self

    def with_ssl(self, keyfile: str, certfile: str) -> Self:
        """Configure SSL with key and certificate files."""
        self._config.ssl_keyfile = keyfile
        self._config.ssl_certfile = certfile
        return self

    def with_config(self, config: UvicornConfig) -> Self:
        """Set entire uvicorn config at once."""
        self._parent._api.uvicorn = replace(config)
        self._config = self._parent._api.uvicorn
        return self

    def done(self) -> P:
        """Return to the ServerBuilder."""
        return self._parent

    def __call__(self, **fields: Unpack[UvicornFields]) -> P:
        """Set UvicornConfig fields by keyword and return to the ServerBuilder."""
        unknown = set(fields) - _UVICORN_KEYS
        if unknown:
            raise TypeError(f"unknown uvicorn field(s): {', '.join(sorted(unknown))}")
        for key, value in fields.items():
            setattr(self._config, key, value)
        return self.done()
