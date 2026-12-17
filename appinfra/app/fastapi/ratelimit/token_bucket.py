# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Token bucket rate limiter."""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .interface import RateLimiter
from .parsing import parse_rate


@dataclass
class _Bucket:
    """Per-key token bucket state."""

    tokens: float
    last_refill: float


def _extract_ip_from_scope(scope: dict[str, Any]) -> str:
    """Extract client IP from ASGI scope, using direct connection."""
    client = scope.get("client")
    if client:
        return str(client[0])
    return "unknown"


def _extract_ip_with_header(scope: dict[str, Any], header_name: bytes) -> str:
    """The leftmost IP in the *header_name* header, else the peer's."""
    for name, value in scope.get("headers", []):
        if name == header_name:
            # Take leftmost IP for X-Forwarded-For style headers
            decoded: str = value.decode("latin-1").split(",")[0].strip()
            if decoded:
                return decoded
            break  # Header found but empty, fall back to client IP
    return _extract_ip_from_scope(scope)


class TokenBucketLimiter(RateLimiter):
    """A token bucket per key, by default the client IP; thread-safe.

    *rate* is requests per *window* seconds, or a string like "60/min";
    *burst* (default: the rate) is the bucket's size. *proxy_header* names a
    header to take the client IP from, behind a proxy; *key_func* keys by the
    ASGI scope instead, and does not cross to a subprocess.
    """

    def __init__(
        self,
        rate: int | str,
        window: float = 60.0,
        burst: int | None = None,
        key_func: Callable[[dict[str, Any]], str] | None = None,
        proxy_header: str | None = None,
        stale_ttl: float | None = None,
    ) -> None:
        """Limit to *rate*; a bucket idle *stale_ttl* (2 windows) is dropped."""
        if isinstance(rate, str):
            self._max_requests, self._window = parse_rate(rate)
        else:
            if rate <= 0:
                raise ValueError(f"Rate must be positive, got: {rate}")
            if window <= 0:
                raise ValueError(f"Window must be positive, got: {window}")
            self._max_requests = rate
            self._window = window

        if burst is not None and burst <= 0:
            raise ValueError(f"Burst must be positive, got: {burst}")
        self._burst = burst if burst is not None else self._max_requests

        if stale_ttl is not None and stale_ttl <= 0:
            raise ValueError(f"stale_ttl must be positive, got: {stale_ttl}")

        self._refill_rate = self._max_requests / self._window  # tokens per second
        self._stale_ttl = stale_ttl if stale_ttl is not None else self._window * 2

        self._key_func = key_func
        self._proxy_header = (
            proxy_header.lower().encode("latin-1") if proxy_header else None
        )

        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    @property
    def max_requests(self) -> int:
        """Maximum requests per window (the sustained rate)."""
        return self._max_requests

    @property
    def window(self) -> float:
        """Window duration in seconds."""
        return self._window

    @property
    def burst(self) -> int:
        """Maximum burst capacity (bucket size)."""
        return self._burst

    def is_allowed(self, key: str) -> tuple[bool, dict[str, str]]:
        """Check if a request is allowed and consume a token if so."""
        now = time.monotonic()
        with self._lock:
            bucket = self._get_or_create_bucket(key, now)
            self._refill(bucket, now)

            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, self._build_headers(bucket)

            # Denied - calculate retry delay
            headers = self._build_headers(bucket)
            tokens_needed = 1.0 - bucket.tokens
            retry_after = tokens_needed / self._refill_rate
            headers["Retry-After"] = str(int(retry_after) + 1)
            return False, headers

    def extract_key(self, scope: dict[str, Any]) -> str:
        """Extract rate limit key from ASGI scope."""
        if self._key_func is not None:
            return self._key_func(scope)
        if self._proxy_header is not None:
            return _extract_ip_with_header(scope, self._proxy_header)
        return _extract_ip_from_scope(scope)

    def cleanup(self) -> None:
        """Drop idle buckets; skipped while a request holds the lock."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic()
            stale_keys = [
                key
                for key, bucket in self._buckets.items()
                if now - bucket.last_refill > self._stale_ttl
            ]
            for key in stale_keys:
                del self._buckets[key]
        finally:
            self._lock.release()

    def _get_or_create_bucket(self, key: str, now: float) -> _Bucket:
        """Get existing bucket or create a new one at full capacity."""
        if key not in self._buckets:
            self._buckets[key] = _Bucket(tokens=float(self._burst), last_refill=now)
        return self._buckets[key]

    def _refill(self, bucket: _Bucket, now: float) -> None:
        """Refill tokens based on elapsed time since last refill."""
        elapsed = now - bucket.last_refill
        if elapsed > 0:
            bucket.tokens = min(
                self._burst, bucket.tokens + elapsed * self._refill_rate
            )
            bucket.last_refill = now

    def _build_headers(self, bucket: _Bucket) -> dict[str, str]:
        """Build rate limit response headers."""
        return {
            "X-RateLimit-Limit": str(self._max_requests),
            "X-RateLimit-Remaining": str(max(0, int(bucket.tokens))),
        }

    def __getstate__(self) -> dict[str, Any]:
        """The state without the lock, the buckets and key_func."""
        state = self.__dict__.copy()
        del state["_lock"]
        state["_buckets"] = {}
        state["_key_func"] = None
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore the state, with a new lock."""
        self.__dict__.update(state)
        self._lock = threading.Lock()
