# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The FastAPI app a server runs: ServerBuilder records its calls as steps,
replayed on a new app where it runs; in subprocess mode, in the subprocess,
so what a Lazy wraps is made there."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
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

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False
    FastAPI = Request = Response = Any  # type: ignore[assignment,misc]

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
)

Lifespan = Callable[[Any], AbstractAsyncContextManager[None]]
Hooks = dict[str, list[tuple[Any, ...]]]


@dataclass(frozen=True)
class Step:
    """A builder call to replay: a FastAPI app method, or one of HOOKS, with
    its arguments; *rank* orders the FastAPI calls."""

    call: str
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] = field(default_factory=dict)
    rank: int = ROUTE


@dataclass(frozen=True)
class Child:
    """What an app built in the server's subprocess is given: its IPC channel,
    if any, and the run's logger."""

    ipc: IPCChannel | None
    lg: Logger


def check_telemetry(config: ApiConfig) -> None:
    """Refuse a telemetry other than the default on a FastAPI without native telemetry.

    Raises:
        ConfigError: On FastAPI before 0.142, for a telemetry other than appinfra's default.
    """
    if NATIVE_TELEMETRY or config.telemetry == TELEMETRY_DEFAULT:
        return
    import fastapi

    raise ConfigError(
        "ApiConfig.telemetry (api.telemetry in the config) needs FastAPI 0.142 "
        f"or later, installed: {fastapi.__version__}"
    )


def build_app(
    config: ApiConfig, steps: list[Step], child: Child | None = None
) -> FastAPI:
    """Replay *steps* on a new FastAPI app, each Lazy among their arguments
    resolved. In the subprocess, *child*'s IPC channel goes on app.state with
    its health route, and its logger on app.state, on each request's state,
    to each LoggerInjectable argument and to log a callback's failure."""
    ipc, lg = (child.ipc, child.lg) if child is not None else (None, None)
    steps = [_resolved(step, lg) for step in steps]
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
        _add_logger(app, lg)
    _add_callbacks(app, hooks, lg)
    for step in sorted(steps, key=lambda s: s.rank):
        if step.call not in HOOKS:
            getattr(app, step.call)(*step.args, **step.kwargs)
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


def _lifespan(hooks: Hooks, lg: Logger | None) -> Lifespan | None:
    """The user's lifespan, inside the startup and shutdown callbacks."""
    inner = hooks["lifespan"][-1][0] if hooks["lifespan"] else None
    if not (hooks["pre_startup"] or hooks["startup"] or hooks["shutdown"]):
        return cast(Lifespan | None, inner)

    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[None]:
        for callback in hooks["pre_startup"]:
            await _call(callback, "Startup", lg, app)
        try:
            async with inner(app) if inner is not None else contextlib.nullcontext():
                for callback in hooks["startup"]:
                    await _call(callback, "Startup", lg, app)
                yield
        finally:
            for callback in hooks["shutdown"]:
                await _call(callback, "Shutdown", lg, app)

    return lifespan


def _add_callbacks(app: FastAPI, hooks: Hooks, lg: Logger | None) -> None:
    """One middleware running the request, response and exception
    callbacks, each kind in the order registered."""
    requests, responses, failures = (
        hooks["request"],
        hooks["response"],
        hooks["exception"],
    )
    if not (requests or responses or failures):
        return

    async def callbacks(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        for callback in requests:
            await _call(callback, "Request", lg, request)
        try:
            response = await call_next(request)
        except Exception as exc:
            for callback in failures:
                await _call(callback, "Exception", lg, request, exc)
            raise
        for callback in responses:
            response = await _call(callback, "Response", lg, request, response)
            if response is None:
                why = "returned None (must return Response)"
                raise _failed(callback, "Response", lg, ValueError(why), why)
        return response

    app.middleware("http")(callbacks)


async def _call(
    callback: tuple[Any, ...], kind: str, lg: Logger | None, *args: Any
) -> Any:
    """Await *callback* with *args*; a failure is logged to *lg*, if any.

    Raises:
        CallbackError: Naming the callback, if it failed.
    """
    try:
        return await callback[0](*args)
    except Exception as e:
        raise _failed(callback, kind, lg, e, "failed") from e


def _failed(
    callback: tuple[Any, ...], kind: str, lg: Logger | None, error: Exception, why: str
) -> CallbackError:
    """The CallbackError for *callback*, which *why*; *error* is logged to *lg*."""
    name = _name(callback)
    if lg is not None:  # uvicorn's own report of it reaches no appinfra log
        lg.error(
            "callback failed",
            extra={"kind": kind, "callback": name, "exception": error},
        )
    return CallbackError(f"{kind} callback '{name}' {why}")


def _name(callback: tuple[Any, ...]) -> str:
    fn, name = callback
    return str(name or getattr(fn, "__name__", fn))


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


def _add_logger(app: FastAPI, lg: Logger) -> None:
    """*lg* on app.state, for middleware and lifespans, and on each
    request's state, for routes."""
    app.state.lg = lg

    async def inject_logger(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.lg = lg
        return await call_next(request)

    app.middleware("http")(inject_logger)
