# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""FastAPI servers run by uvicorn, here or in a subprocess whose routes send
requests to this process (pip install appinfra[fastapi]). Guide:
docs/api/fastapi.md."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

# ``Lazy`` lives in appinfra.runtime, next to the process tasks it crosses
# into; re-exported here as a convenience for FastAPI users.
from ...runtime import Lazy

# Config classes are always available (no FastAPI dependency)
from .config.api import ApiConfig
from .config.ipc import IPCConfig
from .config.uvicorn import UvicornConfig

# Error classes are always available
from .errors import CallbackError, ConfigError, StartError, StartTimeoutError
from .ratelimit import RateLimiter, RateLimitMiddleware, TokenBucketLimiter

_INSTALL_MSG = "FastAPI is not installed. Install with: pip install appinfra[fastapi]"

# Guard runtime imports for optional dependency
try:
    from .builder.server import ServerBuilder
    from .handlers import ExceptionHandler, LoggerInjectable
    from .runtime.app import SentResponse
    from .runtime.inbox import Inbox
    from .runtime.ipc import IPCChannel
    from .runtime.server import Server
    from .runtime.streaming import IPCStreamingResponse

except ImportError:
    # FastAPI not installed - provide stub classes with clear error messages
    if TYPE_CHECKING:
        # For type checking, import the real types
        from .builder.server import ServerBuilder as ServerBuilder
        from .handlers import ExceptionHandler as ExceptionHandler
        from .handlers import LoggerInjectable as LoggerInjectable
        from .runtime.app import SentResponse as SentResponse
        from .runtime.inbox import Inbox as Inbox
        from .runtime.ipc import IPCChannel as IPCChannel
        from .runtime.server import Server as Server
        from .runtime.streaming import IPCStreamingResponse as IPCStreamingResponse
    else:
        # At runtime without FastAPI, provide helpful stubs

        class ServerBuilder:
            """Stub for ServerBuilder when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)

        class Server:
            """Stub for Server when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)

        class IPCChannel:
            """Stub for IPCChannel when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)

        class Inbox:
            """Stub for Inbox when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)

        class IPCStreamingResponse:
            """Stub for IPCStreamingResponse when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)

        class SentResponse:
            """Stub for SentResponse when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)

        class ExceptionHandler:
            """Stub for ExceptionHandler when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)

        class LoggerInjectable:
            """Stub for LoggerInjectable when FastAPI is not installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise ImportError(_INSTALL_MSG)


__all__ = [
    # Builder
    "ServerBuilder",
    # Runtime
    "Server",
    "Inbox",
    "IPCChannel",
    "IPCStreamingResponse",
    "SentResponse",
    # Config (always available)
    "ApiConfig",
    "UvicornConfig",
    "IPCConfig",
    # Exception handlers (subprocess support)
    "ExceptionHandler",
    "LoggerInjectable",
    # Rate limiting (always available)
    "RateLimiter",
    "RateLimitMiddleware",
    "TokenBucketLimiter",
    # Errors (always available)
    "CallbackError",
    "ConfigError",
    "StartError",
    "StartTimeoutError",
    # Subprocess factory wrapper (always available)
    "Lazy",
]
