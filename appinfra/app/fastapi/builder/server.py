# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Main ServerBuilder for FastAPI servers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Self

from ..ratelimit.interface import RateLimiter

if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.requests import Request
    from starlette.responses import Response

    from ....log import Logger

from dataclasses import replace

from ....runtime import Chan, Lazy, Runtime
from ..config.api import ApiConfig
from ..config.ipc import IPCConfig
from ..ratelimit.middleware import RateLimitMiddleware
from ..runtime.app import RATE_LIMIT, SentResponse, Step
from ..runtime.inbox import KeyOf
from ..runtime.ipc import requests_chan
from ..runtime.server import Server
from .route import RouteConfigurer
from .subprocess import SubprocessConfigurer
from .uvicorn import UvicornConfigurer


def _copy_api(config: ApiConfig) -> ApiConfig:
    """A copy of ``config`` with its nested objects copied as well.

    ``ApiConfig`` holds ``UvicornConfig`` and ``IPCConfig`` by reference, so a
    plain ``replace`` would leave those shared between two owners.
    """
    return replace(
        config,
        uvicorn=replace(config.uvicorn),
        ipc=replace(config.ipc) if config.ipc is not None else None,
    )


class ServerBuilder:
    """
    Fluent builder for FastAPI servers with optional subprocess isolation.

    Follows appinfra.app.AppBuilder patterns:
    - Method chaining with with_*() methods
    - Focused configurers accessed via properties (.routes, .subprocess, .uvicorn)
    - .done() returns to parent builder
    - .build() creates runtime instance

    Example (simple server):
        server = (ServerBuilder(lg, "myapi")
            .with_port(8000)
            .routes
                .with_route("/health", health_handler)
                .with_cors(origins=["*"])
                .done()
            .build())

        server.start()  # Blocking

    Example (subprocess mode with IPC):
        server = (ServerBuilder(lg, "worker-api")
            .with_port(8000)
            .routes
                .with_route("/process", process_handler, methods=["POST"])
                .done()
            .subprocess
                .with_ipc()
                .with_auto_restart(True).with_max_restarts(10)
                .done()
            .build())

        server.start_subprocess()  # Non-blocking

        # Main process answers each request by the key it came under
        for key, request in server.inbox:
            server.inbox.reply(key, process(request))
    """

    def __init__(self, lg: Logger, name: str) -> None:
        """
        Initialize builder.

        Args:
            lg: Logger for subprocess log forwarding
            name: Server name (used for logging)
        """
        self._lg = lg
        self._name = name
        # The builder's state is the config it will build; the facets are
        # views on it, so defaults live in the config dataclasses only.
        self._api = ApiConfig()
        # Set by subprocess.with_ipc(): build() makes the requests Chan
        self._ipc_enabled = False
        # Set by subprocess.with_reply_key(); None: the inbox issues the keys
        self._reply_key: KeyOf | None = None
        # The Runtime the server's subprocess runs on; None: one of its own
        self._runtime: Runtime | None = None
        # The calls the app is built by, replayed where it runs
        self._steps: list[Step] = []

    # Direct configuration methods

    def with_host(self, host: str) -> Self:
        """Set the bind address (default: "0.0.0.0")."""
        self._api.host = host
        return self

    def with_port(self, port: int) -> Self:
        """Set the bind port (default: 8000).

        In subprocess mode, 0 lets the OS pick the port when the subprocess binds;
        Server.port gives it once start_subprocess() returns.
        """
        self._api.port = port
        return self

    def with_title(self, title: str) -> Self:
        """Set API title for OpenAPI docs."""
        self._api.title = title
        return self

    def with_description(self, description: str) -> Self:
        """Set API description for OpenAPI docs."""
        self._api.description = description
        return self

    def with_version(self, version: str) -> Self:
        """Set API version."""
        self._api.version = version
        return self

    def with_docs(self, enabled: bool = True) -> Self:
        """
        Serve or drop /docs, /redoc and /openapi.json (default: dropped).

        The OpenAPI schema lists every route, so these stay off unless
        enabled. Set ``docs_url``, ``redoc_url`` and ``openapi_url`` on
        ``ApiConfig`` for other paths.
        """
        self._api.docs_url = "/docs" if enabled else None
        self._api.redoc_url = "/redoc" if enabled else None
        self._api.openapi_url = "/openapi.json" if enabled else None
        return self

    def with_timeout(self, timeout: float) -> Self:
        """Set default response timeout in seconds."""
        self._api.response_timeout = timeout
        return self

    def with_config(self, config: ApiConfig) -> Self:
        """
        Set entire API configuration at once.

        Useful when loading config from file or environment. The builder
        works on its own copy, so later setters and facets leave the given
        object alone and several builders can share one loaded config.
        """
        self._api = _copy_api(config)
        return self

    # Lifecycle callback methods

    def with_on_startup(
        self,
        callback: Callable[[FastAPI], Awaitable[None]] | Lazy,
        name: str | None = None,
        after_lifespan: bool = True,
    ) -> Self:
        """
        Register a startup callback.

        By default, callbacks run AFTER the user lifespan enters, so user
        dependencies (database, message queues) are initialized first.

        Args:
            callback: Async function with signature `async def callback(app: FastAPI) -> None`
            name: Optional name for debugging/logging
            after_lifespan: If True (default), run after user lifespan enters.
                If False, run before user lifespan (rare, for framework init).

        Example:
            async def log_ready(app: FastAPI) -> None:
                logger.info("Server ready")

            builder.with_on_startup(log_ready)  # runs after lifespan
        """
        hook = "startup" if after_lifespan else "pre_startup"
        self._steps.append(Step(hook, (callback, name)))
        return self

    def with_on_shutdown(
        self,
        callback: Callable[[FastAPI], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """
        Register a shutdown callback.

        The callback runs when the FastAPI app shuts down, after stopping requests.
        Useful for cleaning up per-subprocess state.

        Args:
            callback: Async function with signature `async def callback(app: FastAPI) -> None`
            name: Optional name for debugging/logging

        Example:
            async def close_db(app: FastAPI) -> None:
                await app.state.db.close()

            builder.with_on_shutdown(close_db)
        """
        self._steps.append(Step("shutdown", (callback, name)))
        return self

    def with_lifespan(
        self,
        lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | Lazy,
    ) -> Self:
        """
        Register a lifespan context manager, replacing an earlier one.

        The lifespan combines startup and shutdown in a single context manager.
        This is FastAPI's modern pattern for lifecycle management. Startup
        callbacks run inside it, unless registered with after_lifespan=False,
        and shutdown callbacks after it.

        Args:
            lifespan: Async context manager with signature matching FastAPI's lifespan

        Example:
            @asynccontextmanager
            async def lifespan(app: FastAPI):
                app.state.db = await create_db_pool()
                yield
                await app.state.db.close()

            builder.with_lifespan(lifespan)
        """
        self._steps = [s for s in self._steps if s.call != "lifespan"]
        self._steps.append(Step("lifespan", (lifespan, None)))
        return self

    def with_on_request(
        self,
        callback: Callable[[Request], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """
        Register a request callback.

        The callback runs before each request handler is invoked.
        Useful for logging, authentication checks, or request modification.

        Note: Due to BaseHTTPMiddleware limitations, reading the request body
        (via request.body() or request.json()) in this callback will prevent
        the route handler from reading it again. For body access, use custom
        middleware via routes.with_middleware() instead.

        Args:
            callback: Async function with signature `async def callback(request: Request) -> None`
            name: Optional name for debugging/logging

        Example:
            async def log_request(request: Request) -> None:
                logger.info(f"{request.method} {request.url}")

            builder.with_on_request(log_request)
        """
        self._steps.append(Step("request", (callback, name)))
        return self

    def with_on_response(
        self,
        callback: Callable[[Request, Response], Awaitable[Response]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """
        Register a response callback.

        The callback runs after each request handler completes.
        Can modify and must return the response. Costs each request a task;
        to only see responses, use with_on_response_sent().

        Args:
            callback: Async function with signature
                `async def callback(request: Request, response: Response) -> Response`
            name: Optional name for debugging/logging

        Example:
            async def add_headers(request: Request, response: Response) -> Response:
                response.headers["X-Request-ID"] = str(uuid4())
                return response

            builder.with_on_response(add_headers)
        """
        self._steps.append(Step("response", (callback, name)))
        return self

    def with_on_response_sent(
        self,
        callback: Callable[[Request, SentResponse], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """Await *callback(request, sent)* once each response has ended, as the
        client got it; not for a request that failed before responding."""
        self._steps.append(Step("sent", (callback, name)))
        return self

    def with_on_exception(
        self,
        callback: Callable[[Request, Exception], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """
        Register an exception callback.

        The callback runs when an unhandled exception occurs during request handling.
        Useful for logging, metrics, or alerting. The exception is re-raised after
        all callbacks complete.

        Args:
            callback: Async function with signature
                `async def callback(request: Request, exc: Exception) -> None`
            name: Optional name for debugging/logging

        Example:
            async def log_error(request: Request, exc: Exception) -> None:
                logger.error(f"Error handling {request.url}: {exc}")

            builder.with_on_exception(log_error)
        """
        self._steps.append(Step("exception", (callback, name)))
        return self

    # Rate limiting

    def with_rate_limiter(
        self,
        limiter: RateLimiter | Lazy,
        exempt_paths: list[str] | None = None,
        cleanup_interval: float = 60.0,
    ) -> Self:
        """Configure HTTP rate limiting.

        The limiter controls both the algorithm (token bucket, sliding window,
        etc.) and the key extraction strategy (per-IP, global, custom).
        The middleware returns 429 with Retry-After header when rate limited,
        and injects X-RateLimit-* headers on successful responses.

        Args:
            limiter: Rate limiter instance implementing the RateLimiter ABC
                (from appinfra.app.fastapi.ratelimit).
            exempt_paths: Paths that bypass rate limiting (e.g., ["/health"]).
            cleanup_interval: Seconds between stale entry cleanup (default: 60).

        Returns:
            Self for method chaining.

        Example:
            from appinfra.app.fastapi.ratelimit import TokenBucketLimiter

            server = (ServerBuilder(lg, "api")
                .with_rate_limiter(
                    TokenBucketLimiter(rate="60/min", burst=10),
                    exempt_paths=["/health"],
                )
                .routes.with_route("/health", health).done()
                .build())
        """
        if cleanup_interval <= 0:
            raise ValueError(
                f"cleanup_interval must be positive, got: {cleanup_interval}"
            )
        options = {
            "limiter": limiter,
            "exempt_paths": list(exempt_paths) if exempt_paths else [],
            "cleanup_interval": cleanup_interval,
        }
        step = Step("add_middleware", (RateLimitMiddleware,), options, RATE_LIMIT)
        self._steps.append(step)
        return self

    # Focused configurers

    @property
    def routes(self) -> RouteConfigurer[Self]:
        """Access route and middleware configuration."""
        return RouteConfigurer(self)

    @property
    def subprocess(self) -> SubprocessConfigurer[Self]:
        """Access subprocess and IPC configuration."""
        return SubprocessConfigurer(self)

    @property
    def uvicorn(self) -> UvicornConfigurer[Self]:
        """Access Uvicorn configuration."""
        return UvicornConfigurer(self)

    # Build

    def _build_config(self) -> ApiConfig:
        """A copy of the builder's config, so the Server owns its own and
        later facet calls cannot reach it."""
        return _copy_api(self._api)

    def build(self) -> Server:
        """Build the Server; the builder's later calls do not reach it.

        Raises:
            ConfigError: If a reply key is set without IPC.
        """
        if self._reply_key is not None and not self._ipc_enabled:
            from ..errors import ConfigError

            raise ConfigError("with_reply_key() needs with_ipc()")
        config = self._build_config()
        requests: Chan[Any] | None = None
        if self._ipc_enabled:
            # The one IPCConfig both ends read: it sizes requests here and
            # bounds the requests in flight in the subprocess
            config.ipc = config.ipc or IPCConfig()
            requests = requests_chan(config.ipc)
        return Server(
            lg=self._lg,
            name=self._name,
            config=config,
            steps=list(self._steps),
            requests=requests,
            runtime=self._runtime,
            reply_key=self._reply_key,
        )
