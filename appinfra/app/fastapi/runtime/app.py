# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The FastAPI app a server runs, built by replaying ServerBuilder's calls
where it runs, so what a Lazy wraps is made there."""

from __future__ import annotations

import contextlib
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any, cast

from ....log import Logger
from ....runtime import Lazy
from ..config.api import TELEMETRY_DEFAULT, ApiConfig
from ..errors import CallbackError, ConfigError
from ..handlers import LoggerInjectable
from .ipc import IPCChannel

# Guard FastAPI imports for optional dependency
try:
    from fastapi import FastAPI, Request, Response
    from starlette.datastructures import Headers
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False
    FastAPI = Request = Response = Headers = Any  # type: ignore[assignment,misc]
    ASGIApp = Message = Receive = Scope = Send = Any  # type: ignore[assignment]

# NATIVE_TELEMETRY and check_telemetry() are only for FastAPI before 0.142, which the fastapi
# extra's floor still admits. Once the floor is 0.142 or later, remove both, the
# check_telemetry() call in child.check_config(), and the tests that patch NATIVE_TELEMETRY
try:
    from fastapi.telemetry import TelemetryConfig

    NATIVE_TELEMETRY = True
except ImportError:  # no FastAPI, or one before 0.142, which has no native telemetry
    NATIVE_TELEMETRY = False
    TelemetryConfig = Any  # type: ignore[assignment,misc]

# Replay order: routes before routers, as FastAPI serves the first route that
# matches; each add_middleware() wraps the middleware added before it, so CORS
# is innermost of these and the rate limiters outermost
ROUTE, ROUTER, CORS, MIDDLEWARE, RATE_LIMIT = range(5)

# Steps that are no FastAPI call: callbacks, each step's args (callback, name)
HOOKS = (
    "pre_startup",
    "startup",
    "shutdown",
    "lifespan",
    "request",
    "response",
    "exception",
    "sent",
)

Lifespan = Callable[[Any], AbstractAsyncContextManager[Any]]
# A callback and the name it goes by in errors
NamedCallback = tuple[Callable[..., Any], str | None]
Hooks = dict[str, list[NamedCallback]]


@dataclass(frozen=True)
class Step:
    """A builder call: a FastAPI app method or one of HOOKS, and its arguments."""

    call: str
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] = field(default_factory=dict)
    rank: int = ROUTE


@dataclass(frozen=True)
class Child:
    """What a service's app gets where it runs: its IPC channel and logger."""

    ipc: IPCChannel | None
    lg: Logger


@dataclass(frozen=True)
class SentResponse:
    """A response as it went to the client: *size* bytes of body, *seconds*
    from the request to its end, *complete* unless it ended before its last
    body message (the client gone, or the app failed)."""

    status_code: int
    headers: Headers
    size: int
    seconds: float
    complete: bool


def check_telemetry(config: ApiConfig) -> None:
    """Raise ConfigError for a telemetry config on a FastAPI before 0.142."""
    if NATIVE_TELEMETRY or config.telemetry == TELEMETRY_DEFAULT:
        return
    import fastapi

    raise ConfigError(
        "ApiConfig.telemetry (api.telemetry in the config) needs FastAPI 0.142 "
        f"or later, installed: {fastapi.__version__}"
    )


# FastAPI swaps the process's warning filters while it makes a route: two apps
# built at once, as by workers on threads, would undo each other's swap
_replaying = threading.Lock()


def build_app(
    config: ApiConfig, steps: list[Step], child: Child | None = None
) -> FastAPI:
    """Replay *steps* on a new app, Lazy arguments resolved; in a service,
    *child*'s IPC channel and logger go on app.state."""
    ipc, lg = (child.ipc, child.lg) if child is not None else (None, None)
    steps = [_resolved(step, lg) for step in steps]  # may take long: not locked
    with _replaying:
        return _replayed(config, steps, ipc, lg)


def _replayed(
    config: ApiConfig, steps: list[Step], ipc: IPCChannel | None, lg: Logger | None
) -> FastAPI:
    """A new app with *steps* made on it."""
    hooks = {hook: [s.args for s in steps if s.call == hook] for hook in HOOKS}
    app = FastAPI(
        title=config.title,
        description=config.description,
        version=config.version,
        docs_url=config.docs_url,
        redoc_url=config.redoc_url,
        openapi_url=config.openapi_url,
        lifespan=_lifespan(hooks, lg),
        **_telemetry_arg(config),
    )
    if ipc is not None:
        _add_ipc(app, ipc, config)
    if lg is not None:
        app.state.lg = lg
    _add_callbacks(app, hooks, lg)
    for step in sorted(steps, key=lambda s: s.rank):
        if step.call not in HOOKS:
            getattr(app, step.call)(*step.args, **step.kwargs)
    if hooks["sent"]:  # outermost of the middleware: it sees what the client gets
        app.add_middleware(_Sent, callbacks=hooks["sent"], lg=lg)
    return app


def _resolved(step: Step, lg: Logger | None) -> Step:
    args = tuple(_value(arg, lg) for arg in step.args)
    kwargs = {key: _value(value, lg) for key, value in step.kwargs.items()}
    return replace(step, args=args, kwargs=kwargs)


def _value(value: Any, lg: Logger | None) -> Any:
    """*value*, resolved if a Lazy, given *lg* if it takes one."""
    if isinstance(value, Lazy):
        value = value.resolve()
    # A class has the method too, unbound: only instances take a logger
    injectable = isinstance(value, LoggerInjectable) and not isinstance(value, type)
    if lg is not None and injectable:
        value.set_logger(lg)
    return value


def _telemetry_arg(config: ApiConfig) -> dict[str, Any]:
    """FastAPI's telemetry= argument, on a FastAPI that takes it."""
    check_telemetry(config)
    if NATIVE_TELEMETRY:
        # The configured mapping as given: TelemetryConfig is a TypedDict
        return {"telemetry": cast(TelemetryConfig, config.telemetry)}
    return {}


def _lifespan(hooks: Hooks, lg: Logger | None) -> Lifespan:
    """The user's lifespan, inside the startup and shutdown callbacks. Never
    None: in an app without one, FastAPI runs a router's own hooks twice."""
    inner = hooks["lifespan"][-1][0] if hooks["lifespan"] else None

    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[Any]:
        for callback in hooks["pre_startup"]:
            await _call(callback, "Startup", lg, app)
        try:
            # What it yields becomes request.state
            async with inner(app) if inner else contextlib.nullcontext() as state:
                if not isinstance(state, Mapping | None):
                    what = f"a mapping or nothing, not {type(state).__name__}"
                    raise TypeError(f"the lifespan must yield {what}")
                for callback in hooks["startup"]:
                    await _call(callback, "Startup", lg, app)
                yield state
        except BaseException as e:
            _noted(e, await _observe(hooks["shutdown"], "Shutdown", lg, app))
            raise
        for callback in hooks["shutdown"]:
            await _call(callback, "Shutdown", lg, app)

    return lifespan


def _add_callbacks(app: FastAPI, hooks: Hooks, lg: Logger | None) -> None:
    """The request and exception callbacks' middleware, inside the response
    callbacks': an exception callback sees the app's errors only."""
    # With response callbacks, request callbacks share their Request: one body
    requests, responses = hooks["request"], hooks["response"]
    inner = [] if responses else requests
    if inner or hooks["exception"]:
        app.add_middleware(
            _Callbacks, requests=inner, failures=hooks["exception"], lg=lg
        )
    if responses:
        app.middleware("http")(_responses(requests, responses, lg))


class _Callbacks:
    """Raw ASGI middleware awaiting the request and exception callbacks."""

    def __init__(
        self,
        app: ASGIApp,
        requests: list[NamedCallback],
        failures: list[NamedCallback],
        lg: Logger | None,
    ) -> None:
        self.app = app
        self._requests = requests
        self._failures = failures
        self._lg = lg

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run an HTTP request through the callbacks; pass other scopes."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        replay = _Replay(receive)
        request = Request(scope, replay.taken)
        for callback in self._requests:
            await _call(callback, "Request", self._lg, request)
        try:
            await self.app(scope, replay, send)
        except Exception as exc:
            failures = await _observe(
                self._failures, "Exception", self._lg, request, exc
            )
            _noted(exc, failures)
            raise


class _Replay:
    """An ASGI receive that serves the app what the callbacks took first."""

    def __init__(self, receive: Receive) -> None:
        self._receive = receive
        self._taken: deque[Message] = deque()

    async def taken(self) -> Message:
        """Receive for the callbacks, keeping each message for the app."""
        message = await self._receive()
        self._taken.append(message)
        return message

    async def __call__(self) -> Message:
        """Receive for the app."""
        return self._taken.popleft() if self._taken else await self._receive()


def _responses(
    requests: list[NamedCallback], callbacks: list[NamedCallback], lg: Logger | None
) -> Callable[[Request, Callable[[Request], Awaitable[Response]]], Awaitable[Response]]:
    """The response callbacks' BaseHTTPMiddleware, running *requests* first:
    each gets a replaceable Response."""

    async def responses(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        for callback in requests:
            await _call(callback, "Request", lg, request)
        response = await call_next(request)
        for callback in callbacks:
            response = await _call(callback, "Response", lg, request, response)
            if response is None:
                why = "returned None (must return Response)"
                raise _failed(callback, "Response", lg, ValueError(why), why)
        return response

    return responses


class _Sent:
    """Raw ASGI middleware awaiting the sent callbacks once a response ends."""

    def __init__(
        self, app: ASGIApp, callbacks: list[NamedCallback], lg: Logger | None
    ) -> None:
        self.app = app
        self._callbacks = callbacks
        self._lg = lg

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Watch an HTTP response's messages, then tell the callbacks."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        began = time.monotonic()
        seen = _Seen()

        async def watched(message: Message) -> None:
            await send(message)
            seen.see(message)

        try:
            await self.app(scope, receive, watched)
        except BaseException as e:
            await self._tell(Request(scope, receive), seen, began, failed=e)
            raise
        await self._tell(Request(scope, receive), seen, began, failed=None)

    async def _tell(
        self, request: Request, seen: _Seen, began: float, failed: BaseException | None
    ) -> None:
        """Await every sent callback; raise the first failure, or, if the app
        *failed*, note each on its error."""
        # A request the app failed before responding has no response to tell:
        # the exception callbacks see it
        if seen.start is None:
            return
        ended = seen.ended if seen.ended is not None else time.monotonic()
        sent = seen.response(ended - began)
        failures = await _observe(self._callbacks, "Sent", self._lg, request, sent)
        if failed is not None:
            _noted(failed, failures)
        elif failures:
            raise failures[0]


@dataclass
class _Seen:
    """What the messages of one response told so far."""

    start: Message | None = None
    size: int = 0
    complete: bool = False
    ended: float | None = None  # when the last body message went out

    def see(self, message: Message) -> None:
        """Take in a message sent to the client."""
        if message["type"] == "http.response.start":
            self.start = message
        elif message["type"] == "http.response.body":
            self.size += len(message.get("body", b""))
            self.complete = not message.get("more_body", False)
            if self.complete:
                self.ended = time.monotonic()

    def response(self, seconds: float) -> SentResponse:
        """The response seen, *seconds* after its request came."""
        assert self.start is not None
        headers = Headers(raw=list(self.start.get("headers", [])))
        return SentResponse(
            self.start["status"], headers, self.size, seconds, self.complete
        )


async def _call(
    callback: NamedCallback, kind: str, lg: Logger | None, *args: Any
) -> Any:
    """Await *callback* with *args*; CallbackError naming it if it fails."""
    try:
        return await callback[0](*args)
    except Exception as e:
        raise _failed(callback, kind, lg, e, "failed") from e


async def _observe(
    callbacks: list[NamedCallback], kind: str, lg: Logger | None, *args: Any
) -> list[CallbackError]:
    """Await every one of *callbacks* with *args*; the failures."""
    failures = []
    for callback in callbacks:
        try:
            await _call(callback, kind, lg, *args)
        except CallbackError as e:
            failures.append(e)
    return failures


def _noted(error: BaseException, failures: list[CallbackError]) -> None:
    """Note each of *failures* on *error*, the app's, which goes on."""
    for failure in failures:
        error.add_note(f"{failure}: {failure.__cause__!r}")


def _failed(
    callback: NamedCallback, kind: str, lg: Logger | None, error: Exception, why: str
) -> CallbackError:
    """The CallbackError for *callback*, which *why*; *error* is logged to *lg*."""
    name = _name(callback)
    if lg is not None:  # uvicorn's own report of it reaches no appinfra log
        lg.error(
            "callback failed",
            extra={"kind": kind, "callback": name, "exception": error},
        )
    return CallbackError(f"{kind} callback '{name}' {why}")


def _name(callback: NamedCallback) -> str:
    fn, name = callback
    return str(name or getattr(fn, "__name__", None) or fn)


def _add_ipc(app: FastAPI, ipc: IPCChannel, config: ApiConfig) -> None:
    """*ipc* on app.state, and the health route reporting it if enabled."""
    app.state.ipc_channel = ipc
    if config.ipc is None or not config.ipc.enable_health_reporting:
        return

    async def health() -> dict[str, Any]:
        return {"status": "ok", "ipc": ipc.health_status}

    app.add_api_route(
        "/_health",
        health,
        methods=["GET"],
        tags=["Health"],
        summary="Health check with IPC status",
    )
