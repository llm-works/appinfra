# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Rate limiter interface."""

from abc import ABC, abstractmethod
from typing import Any


class RateLimiter(ABC):
    """An HTTP rate limiter: its algorithm and what it keys requests by.

    Not appinfra.rate_limit.RateLimiter, which paces one caller. Its methods
    are synchronous, and thread safety is the implementation's.
    """

    @abstractmethod
    def is_allowed(self, key: str) -> tuple[bool, dict[str, str]]:
        """Whether a request under *key* may proceed, and the headers to send:
        Retry-After, in seconds, when it may not."""
        ...  # pragma: no cover

    @abstractmethod
    def extract_key(self, scope: dict[str, Any]) -> str:
        """The key of the request of ASGI *scope*."""
        ...  # pragma: no cover

    def cleanup(self) -> None:
        """Drop stale keys; the middleware calls it periodically."""
