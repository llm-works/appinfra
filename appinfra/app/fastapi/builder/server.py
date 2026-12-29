# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Main ServerBuilder for FastAPI servers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Self

from ..ratelimit.interface import RateLimiter

if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.requests import Request
    from starlette.responses import Response

    from ....log import Logger

from dataclasses import replace

from ....runtime import Inbox, Lazy, Runtime, Target
from ....runtime.chan.inbox import KeyOf
from ..config.api import ApiConfig
from ..config.ipc import IPCConfig
from ..errors import ConfigError
from ..ratelimit.middleware import RateLimitMiddleware
from ..runtime.app import RATE_LIMIT, SentResponse, Step
from ..runtime.child import Uvicorn, check_config
from ..runtime.server import Server
from ..runtime.workers import Workers
from .route import RouteConfigurer
from .subprocess import SubprocessConfigurer
from .uvicorn import UvicornConfigurer


def _copy_api(config: ApiConfig) -> ApiConfig:
    """A copy of *config*, its nested configs copied too."""
    return replace(
        config,
        uvicorn=replace(config.uvicorn),
        ipc=replace(config.ipc) if config.ipc is not None else None,
    )


class ServerBuilder:
    """Fluent builder for a FastAPI server, run here or in a subprocess.

    Example:
        server = (ServerBuilder(lg, "api")
            .routes.with_route("/work", work, methods=["POST"]).done()
            .subprocess.with_ipc().done()
            .build())
        server.start_subprocess()
        for key, request in server.inbox:
            server.inbox.reply(key, handle(request))
    """

    def __init__(self, lg: Logger, name: str) -> None:
        """Start a builder for the server *name*."""
        self._lg = lg
        self._name = name
        # The builder's state is the config it will build; the facets are
        # views on it, so defaults live in the config dataclasses only.
        self._api = ApiConfig()
        # Set by subprocess.with_ipc(): build() makes the server's inbox
        self._ipc_enabled = False
        # Set by subprocess.with_reply_key(); None: the inbox issues the keys
        self._reply_key: KeyOf | None = None
        # The Runtime the server's subprocess runs on; None: one of its own
        self._runtime: Runtime | None = None
        # Where several workers run; set by uvicorn.with_workers()
        self._workers_target = Target.ISOLATED
        # The calls the app is built by, replayed where it runs
        self._steps: list[Step] = []

    # Direct configuration methods

    def with_host(self, host: str) -> Self:
        """Set the bind address (default: "0.0.0.0")."""
        self._api.host = host
        return self

    def with_port(self, port: int) -> Self:
        """Set the bind port (default 8000); 0 lets the OS pick, as Server.port says."""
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
        """Serve /docs, /redoc and /openapi.json; off by default, as they list
        every route. ApiConfig's *_url fields set other paths."""
        self._api.docs_url = "/docs" if enabled else None
        self._api.redoc_url = "/redoc" if enabled else None
        self._api.openapi_url = "/openapi.json" if enabled else None
        return self

    def with_timeout(self, timeout: float) -> Self:
        """Set default response timeout in seconds."""
        self._api.response_timeout = timeout
        return self

    def with_config(self, config: ApiConfig) -> Self:
        """Set the whole API config; the builder works on a copy of it."""
        self._api = _copy_api(config)
        return self

    # The runs of a service, or of a server in a subprocess

    def with_auto_restart(self, enabled: bool = True) -> Self:
        """Restart a run that fails (the default)."""
        self._api.auto_restart = enabled
        return self

    def with_restart_delay(self, seconds: float) -> Self:
        """Seconds to wait before a restart."""
        self._api.restart_delay = seconds
        return self

    def with_max_restarts(self, count: int) -> Self:
        """Restarts in a row before giving up, 0 for no limit; a run that
        serves starts the count again."""
        self._api.max_restarts = count
        return self

    def with_start_timeout(self, seconds: float) -> Self:
        """Seconds a run has to serve, else it is stopped as a failure."""
        self._api.start_timeout = seconds
        return self

    # Lifecycle callback methods

    def with_on_startup(
        self,
        callback: Callable[[FastAPI], Awaitable[None]] | Lazy,
        name: str | None = None,
        after_lifespan: bool = True,
    ) -> Self:
        """Await *callback(app)* at startup, inside the lifespan; before it with
        after_lifespan=False. *name* names it in errors."""
        hook = "startup" if after_lifespan else "pre_startup"
        self._steps.append(Step(hook, (callback, name)))
        return self

    def with_on_shutdown(
        self,
        callback: Callable[[FastAPI], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """Await *callback(app)* at shutdown, after the lifespan."""
        self._steps.append(Step("shutdown", (callback, name)))
        return self

    def with_lifespan(
        self,
        lifespan: Callable[
            [FastAPI], AbstractAsyncContextManager[Mapping[str, Any] | None]
        ]
        | Lazy,
    ) -> Self:
        """Set FastAPI's lifespan, replacing an earlier one. It yields a mapping,
        which becomes request.state, or nothing."""
        self._steps = [s for s in self._steps if s.call != "lifespan"]
        self._steps.append(Step("lifespan", (lifespan, None)))
        return self

    def with_on_request(
        self,
        callback: Callable[[Request], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """Await *callback(request)* before each request; a body it reads still
        reaches the route."""
        self._steps.append(Step("request", (callback, name)))
        return self

    def with_on_response(
        self,
        callback: Callable[[Request, Response], Awaitable[Response]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """Await *callback(request, response)* after each request; it returns
        the response to send. A body the route read is readable there only
        if a request callback read it first. Costs each request a task; to
        only see responses, use with_on_response_sent()."""
        self._steps.append(Step("response", (callback, name)))
        return self

    def with_on_response_sent(
        self,
        callback: Callable[[Request, SentResponse], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """Await *callback(request, sent)* once each response has ended, as the
        client got it; not for an unhandled error's 500; exception callbacks
        see one the route raises. The request body is not readable there."""
        self._steps.append(Step("sent", (callback, name)))
        return self

    def with_on_exception(
        self,
        callback: Callable[[Request, Exception], Awaitable[None]] | Lazy,
        name: str | None = None,
    ) -> Self:
        """Await *callback(request, exc)* on a request's unhandled error, then
        raise it on."""
        self._steps.append(Step("exception", (callback, name)))
        return self

    # Rate limiting

    def with_rate_limiter(
        self,
        limiter: RateLimiter | Lazy,
        exempt_paths: list[str] | None = None,
        cleanup_interval: float = 60.0,
    ) -> Self:
        """Limit requests by *limiter*, but to *exempt_paths*: a denied one
        gets 429 with Retry-After, an allowed one's response the limiter's
        headers (X-RateLimit-*). Stale entries go every *cleanup_interval*
        seconds."""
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
        """A copy of the builder's config, for the Server."""
        return _copy_api(self._api)

    def build(self) -> Server:
        """Build the Server; the builder's later calls do not reach it.

        Raises:
            ConfigError: If a reply key is set without IPC, worker threads with
                it, or an IPC limit is not a positive number.
        """
        config = self._build_config()
        return Server(
            lg=self._lg,
            name=self._name,
            config=config,
            steps=list(self._steps),
            inbox=self._build_inbox(config),
            runtime=self._runtime,
            workers_target=self._workers_target,
        )

    def build_service(self, *, depends_on: tuple[str, ...] = ()) -> Uvicorn | Workers:
        """Build the server as a service, for an App's runtime().with_service()
        or a Services: on a thread of this process, or with IPC in a subprocess,
        its requests taken by the service's inbox; of several workers, one that
        runs them. Each call makes a new inbox: with IPC, not for a function
        given to with_service(), which is called again for each restart.
        *depends_on* names the services its routes need.

        Raises:
            ConfigError: As build() does, for a config it cannot serve by, or
                after subprocess.with_runtime().
        """
        if self._runtime is not None:
            raise ConfigError("with_runtime() is for build(): spawn a service instead")
        config = self._build_config()
        check_config(config)
        inbox = self._build_inbox(config)
        server = (self._name, list(self._steps), config, inbox, depends_on)
        if config.uvicorn.workers > 1:
            return Workers(*server, self._workers_target)
        return Uvicorn(*server)

    def _build_inbox(self, config: ApiConfig) -> Inbox | None:
        """The inbox of the server's requests, with the limits of *config*;
        None without IPC."""
        if not self._ipc_enabled:
            if self._reply_key is not None:
                raise ConfigError("with_reply_key() needs with_ipc()")
            return None
        if config.uvicorn.workers != 1 and self._workers_target is Target.LOCAL:
            raise ConfigError("workers with IPC run in processes of their own")
        config.ipc = config.ipc or IPCConfig()
        try:
            return Inbox(config.ipc.inbox_config(), self._reply_key)
        except ValueError as e:
            raise ConfigError(f"ipc: {e}") from e
