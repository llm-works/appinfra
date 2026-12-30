# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Uvicorn server configuration."""

from dataclasses import dataclass
from typing import Any


@dataclass
class UvicornConfig:
    """uvicorn's settings, as uvicorn.run() names them; None: no limit."""

    workers: int = 1
    timeout_keep_alive: int = 5
    limit_concurrency: int | None = None
    limit_max_requests: int | None = None
    backlog: int = 2048
    log_level: str = "warning"
    access_log: bool = False
    ssl_keyfile: str | None = None
    ssl_certfile: str | None = None
    # Within what a stop gives: 5 s of stop(), 2.9 s as the runtime shuts down,
    # but 1 s to each of several workers there, unless its stop_share is 1.0
    timeout_graceful_shutdown: int | None = 2

    def to_uvicorn_kwargs(self) -> dict[str, Any]:
        """uvicorn.run()'s keywords; unset ones left to uvicorn's defaults."""
        kwargs: dict[str, Any] = {
            "workers": self.workers,
            "timeout_keep_alive": self.timeout_keep_alive,
            "backlog": self.backlog,
            "log_level": self.log_level,
            "access_log": self.access_log,
        }

        if self.timeout_graceful_shutdown is not None:
            kwargs["timeout_graceful_shutdown"] = self.timeout_graceful_shutdown

        if self.limit_concurrency is not None:
            kwargs["limit_concurrency"] = self.limit_concurrency

        if self.limit_max_requests is not None:
            kwargs["limit_max_requests"] = self.limit_max_requests

        if self.ssl_keyfile and self.ssl_certfile:
            kwargs["ssl_keyfile"] = self.ssl_keyfile
            kwargs["ssl_certfile"] = self.ssl_certfile

        return kwargs
