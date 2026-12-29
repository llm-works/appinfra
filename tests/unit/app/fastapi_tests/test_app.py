# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""build_app(): ServerBuilder's recorded steps replayed on a real FastAPI
app, driven in this process through httpx2's ASGI transport."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from starlette.background import BackgroundTask
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware

from appinfra.app.fastapi import SentResponse, ServerBuilder
from appinfra.app.fastapi.config.ipc import IPCConfig
from appinfra.app.fastapi.errors import CallbackError, ConfigError
from appinfra.app.fastapi.ratelimit.middleware import RateLimitMiddleware
from appinfra.app.fastapi.runtime.app import Child, build_app
from appinfra.app.fastapi.runtime.ipc import IPCChannel
from appinfra.runtime import Inbox, InboxConfig, Lazy

pytest.importorskip("fastapi", reason="FastAPI is not installed")

from fastapi import APIRouter, FastAPI, Request  # noqa: E402  # after the skip
from fastapi.responses import JSONResponse, StreamingResponse  # noqa: E402  # after the skip


async def _ok() -> dict[str, str]:
    return {"from": "route"}


async def _cut() -> StreamingResponse:
    """A stream failing with ValueError("cut") after its first value."""

    async def values() -> AsyncIterator[bytes]:
        yield b"ab"
        raise ValueError("cut")

    return StreamingResponse(values())


def _observer(ran: list[str], name: str, fails: bool = False) -> Any:
    """A callback adding *name* to *ran*, then raising OSError(name) if it *fails*."""

    async def observe(*_args: Any) -> None:
        ran.append(name)
        if fails:
            raise OSError(name)

    return observe


def _make_handler(tag: str) -> Any:
    """A module-level factory, for Lazy."""

    async def handler() -> dict[str, str]:
        return {"from": tag}

    return handler


def _make_limiter() -> Any:
    limiter = MagicMock()
    limiter.tag = "lazy"
    return limiter


class Observer(BaseHTTPMiddleware):
    """Records the loggers a user middleware sees."""

    seen: dict[str, Any] = {}

    async def dispatch(self, request: Any, call_next: Any) -> Any:
        Observer.seen = {
            "app": getattr(request.app.state, "lg", None),
            "request": getattr(request.state, "lg", None),
        }
        return await call_next(request)


def _builder() -> ServerBuilder:
    return ServerBuilder(MagicMock(), "test")


def _built(builder: ServerBuilder, ipc: Any = None, lg: Any = None) -> FastAPI:
    """Built as in the subprocess when given *ipc* or *lg*."""
    child = None if ipc is None and lg is None else Child(ipc, lg or MagicMock())
    return build_app(builder._api, builder._steps, child)


async def _get(app: FastAPI, path: str) -> httpx2.Response:
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.get(path)


def _classes(app: FastAPI) -> list[Any]:
    """The app's middleware, outermost first."""
    return [m.cls for m in app.user_middleware]


class TestReplay:
    @pytest.mark.asyncio
    async def test_the_builders_calls_make_the_app(self):
        router = APIRouter()
        router.add_api_route("/in", _ok)

        async def teapot(request: Any, exc: Exception) -> JSONResponse:
            return JSONResponse({"error": str(exc)}, status_code=418)

        async def fails() -> None:
            raise ValueError("no")

        builder = (
            _builder()
            .routes.with_route("/ok", _ok)
            .with_route("/fails", fails)
            .with_router(router, prefix="/r")
            .with_exception_handler(ValueError, teapot)
            .done()
        )
        app = _built(builder)

        assert (await _get(app, "/ok")).json() == {"from": "route"}
        assert (await _get(app, "/r/in")).json() == {"from": "route"}
        failed = await _get(app, "/fails")
        assert (failed.status_code, failed.json()) == (418, {"error": "no"})

    @pytest.mark.asyncio
    async def test_routes_come_before_routers_whatever_the_call_order(self):
        """FastAPI serves the first route that matches."""
        router = APIRouter()
        router.add_api_route("/x", _make_handler("router"))
        builder = (
            _builder()
            .routes.with_router(router)
            .with_route("/x", _make_handler("route"))
            .done()
        )

        assert (await _get(_built(builder), "/x")).json() == {"from": "route"}

    def test_middleware_order_does_not_follow_the_call_order(self):
        """Rate limiters outermost, then the user's middleware, then CORS."""
        builder = (
            _builder()
            .with_rate_limiter(MagicMock())
            .routes.with_cors(origins=["*"])
            .with_middleware(Observer)
            .done()
        )

        assert _classes(_built(builder)) == [
            RateLimitMiddleware,
            Observer,
            CORSMiddleware,
        ]

    def test_a_later_with_cors_replaces_the_earlier(self):
        builder = _builder().routes.with_cors(["a"]).with_cors(["b"]).done()

        (cors,) = _built(builder).user_middleware
        assert cors.kwargs["allow_origins"] == ["b"]

    @pytest.mark.asyncio
    async def test_a_lazy_argument_is_made_in_each_build(self):
        """The builder keeps the Lazy: a subprocess gets the factory's name,
        and makes what it builds itself."""
        lazy = Lazy(f"{__name__}:_make_handler", "lazy")
        builder = (
            _builder()
            .with_rate_limiter(Lazy(f"{__name__}:_make_limiter"))
            .routes.with_route("/x", lazy)
            .done()
        )
        app = _built(builder)

        assert builder._steps[1].args[1] is lazy
        limiter = app.user_middleware[0].kwargs["limiter"]
        assert limiter.tag == "lazy"
        app.user_middleware.clear()  # the mocked limiter would answer
        assert (await _get(app, "/x")).json() == {"from": "lazy"}

    def test_the_config_names_the_app(self):
        builder = _builder().with_title("T").with_version("9").with_docs(True)

        app = _built(builder)

        assert (app.title, app.version, app.docs_url) == ("T", "9", "/docs")


class TestSubprocessMode:
    """What build_app() adds with the subprocess's IPC channel and logger."""

    @pytest.mark.asyncio
    async def test_the_ipc_channel_is_on_the_app_with_its_health_route(self):
        ipc = IPCChannel(Inbox(InboxConfig(max_pending=3)).client())
        builder = _builder().subprocess.with_ipc().done()
        builder._api.ipc = IPCConfig()

        app = _built(builder, ipc)

        assert app.state.ipc_channel is ipc
        health = (await _get(app, "/_health")).json()
        assert health["ipc"]["max_pending"] == 3

    @pytest.mark.asyncio
    async def test_no_health_route_when_disabled(self):
        ipc = IPCChannel(Inbox(InboxConfig()).client())
        builder = _builder().subprocess.with_ipc().with_health_reporting(False).done()

        app = _built(builder, ipc)

        assert (await _get(app, "/_health")).status_code == 404

    @pytest.mark.asyncio
    async def test_the_logger_is_on_the_app_only(self):
        """Middleware and routes find it on app.state; no middleware puts it
        on each request's state."""
        lg = MagicMock()

        async def logged(request: Request) -> dict[str, bool]:
            on_request = getattr(request.state, "lg", None)
            return {"lg": request.app.state.lg is lg and on_request is None}

        builder = (
            _builder().routes.with_middleware(Observer).with_route("/lg", logged).done()
        )
        app = _built(builder, lg=lg)

        assert (await _get(app, "/lg")).json() == {"lg": True}
        assert Observer.seen == {"app": lg, "request": None}

    def test_a_logger_injectable_argument_gets_the_logger(self):
        """Any argument that takes one, its class excepted."""

        class Handler:
            def set_logger(self, lg: Any) -> None:
                self.lg = lg

            async def __call__(self, request: Any, exc: Exception) -> Any:
                return None

        handler, lg = Handler(), MagicMock()
        builder = (
            _builder()
            .routes.with_exception_handler(ValueError, handler)
            .with_middleware(Handler)
            .done()
        )

        _built(builder)
        assert not hasattr(handler, "lg")
        _built(builder, lg=lg)
        assert handler.lg is lg


class TestLifespan:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("callbacks", [0, 1])
    async def test_what_a_lifespan_yields_is_passed_on(self, callbacks: int):
        """It becomes request.state, with callbacks around the lifespan or not."""

        @asynccontextmanager
        async def lifespan(app: Any):
            yield {"db": "conn"}

        builder = _builder().with_lifespan(lifespan)
        for _ in range(callbacks):
            builder.with_on_startup(AsyncMock())
        app = _built(builder)

        async with app.router.lifespan_context(app) as state:
            assert state == {"db": "conn"}

    @pytest.mark.asyncio
    async def test_a_lifespan_that_yields_no_mapping_fails_the_startup(self):
        """An empty value too, which FastAPI takes for nothing."""

        @asynccontextmanager
        async def lifespan(app: Any):
            yield []

        app = _built(_builder().with_lifespan(lifespan))

        with pytest.raises(TypeError, match="a mapping or nothing, not list"):
            async with app.router.lifespan_context(app):
                pass

    @pytest.mark.asyncio
    async def test_a_routers_own_hooks_run_once(self):
        """FastAPI runs them twice in an app without a lifespan of its own."""
        ran: list[str] = []
        router = APIRouter(
            on_startup=[lambda: ran.append("up")],
            on_shutdown=[lambda: ran.append("down")],
        )
        app = _built(_builder().routes.with_router(router).done())

        async with app.router.lifespan_context(app):
            assert ran == ["up"]
        assert ran == ["up", "down"]

    @pytest.mark.asyncio
    async def test_the_callbacks_run_around_the_lifespan_in_order(self):
        """pre_startup before it, startup inside it, shutdown after it."""
        calls: list[str] = []

        def note(what: str) -> Any:
            async def callback(app: Any) -> None:
                calls.append(what)

            return callback

        @asynccontextmanager
        async def lifespan(app: Any):
            calls.append("enter")
            yield
            calls.append("exit")

        builder = (
            _builder()
            .with_lifespan(lambda app: None)  # replaced by the next
            .with_lifespan(lifespan)
            .with_on_shutdown(note("down"))
            .with_on_startup(note("up"))
            .with_on_startup(note("first"), after_lifespan=False)
        )
        app = _built(builder)

        async with app.router.lifespan_context(app):
            assert calls == ["first", "enter", "up"]
        assert calls == ["first", "enter", "up", "exit", "down"]

    @pytest.mark.asyncio
    async def test_a_failed_startup_names_its_callback_and_still_shuts_down(self):
        """With every shutdown callback, one that fails too noted on its error."""
        down: list[bool] = []

        async def fails(app: Any) -> None:
            raise OSError("no db")

        async def shutdown(app: Any) -> None:
            down.append(True)

        builder = _builder().with_on_startup(fails, name="db")
        builder.with_on_shutdown(fails, name="close").with_on_shutdown(shutdown)
        app = _built(builder)

        with pytest.raises(CallbackError, match="Startup callback 'db'") as raised:
            async with app.router.lifespan_context(app):
                pass
        note = "Shutdown callback 'close' failed: OSError('no db')"
        assert raised.value.__notes__ == [note]
        assert down == [True]

    @pytest.mark.asyncio
    async def test_a_failed_shutdown_names_its_callback(self):
        async def close(app: Any) -> None:
            raise OSError("gone")

        app = _built(_builder().with_on_shutdown(close))

        with pytest.raises(CallbackError, match="Shutdown callback 'close'"):
            async with app.router.lifespan_context(app):
                pass

    @pytest.mark.asyncio
    async def test_a_failed_shutdown_is_logged(self):
        """uvicorn's own report of it reaches no appinfra log."""
        error = OSError("gone")

        async def close(app: Any) -> None:
            raise error

        lg = MagicMock()
        app = _built(_builder().with_on_shutdown(close), lg=lg)

        with pytest.raises(CallbackError):
            async with app.router.lifespan_context(app):
                pass
        assert lg.error.call_args.kwargs["extra"]["exception"] is error


class TestRequestCallbacks:
    @pytest.mark.asyncio
    async def test_request_and_response_callbacks_run_around_each_request(self):
        calls: list[str] = []

        async def before(request: Any) -> None:
            calls.append("before")

        def header(value: str) -> Any:
            async def after(request: Any, response: Any) -> Any:
                calls.append(value)
                response.headers["x-seen"] = value
                return response

            return after

        builder = (
            _builder()
            .with_on_request(before)
            .with_on_response(header("1"))
            .with_on_response(header("2"))
            .routes.with_route("/ok", _ok)
            .done()
        )

        response = await _get(_built(builder), "/ok")

        assert calls == ["before", "1", "2"]
        assert response.headers["x-seen"] == "2"

    @pytest.mark.asyncio
    async def test_a_body_a_request_callback_reads_still_reaches_the_route(self):
        async def peek(request: Request) -> None:
            await request.body()

        async def route(request: Request) -> dict[str, int]:
            return {"len": len(await request.body())}

        builder = _builder().with_on_request(peek)
        builder.routes.with_route("/r", route, methods=["POST"])
        transport = httpx2.ASGITransport(app=_built(builder))

        async with httpx2.AsyncClient(transport=transport, base_url="http://t") as c:
            # The deadline is the failure path: a body not replayed hangs the route
            response = await asyncio.wait_for(c.post("/r", content=b"hello"), 5.0)

        assert response.json() == {"len": 5}

    @pytest.mark.asyncio
    async def test_request_and_response_callbacks_both_read_the_body(self):
        bodies: list[bytes] = []

        async def peek(request: Request) -> None:
            bodies.append(await request.body())

        async def after(request: Request, response: Any) -> Any:
            bodies.append(await request.body())
            return response

        async def route(request: Request) -> dict[str, int]:
            return {"len": len(await request.body())}

        builder = _builder().with_on_request(peek).with_on_response(after)
        builder.routes.with_route("/r", route, methods=["POST"])
        transport = httpx2.ASGITransport(app=_built(builder))

        async with httpx2.AsyncClient(transport=transport, base_url="http://t") as c:
            response = await asyncio.wait_for(c.post("/r", content=b"hello"), 5.0)

        assert response.json() == {"len": 5}
        assert bodies == [b"hello", b"hello"]

    @pytest.mark.asyncio
    async def test_exception_callbacks_see_a_stream_that_fails_midway(self):
        seen: list[str] = []

        async def on_error(request: Any, exc: Exception) -> None:
            seen.append(str(exc))

        builder = _builder().with_on_exception(on_error)
        builder.routes.with_route("/s", _cut)

        with pytest.raises(ValueError, match="cut"):
            await _get(_built(builder), "/s")
        assert seen == ["cut"]

    @pytest.mark.asyncio
    async def test_exception_callbacks_see_the_error_which_goes_on(self):
        seen: list[Exception] = []

        async def on_error(request: Any, exc: Exception) -> None:
            seen.append(exc)

        async def fails() -> None:
            raise ValueError("no")

        builder = (
            _builder().with_on_exception(on_error).routes.with_route("/x", fails).done()
        )

        with pytest.raises(ValueError, match="no"):
            await _get(_built(builder), "/x")
        assert [str(e) for e in seen] == ["no"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["request", "response"])
    async def test_a_failed_callback_is_named(self, kind: str):
        """CallbackError, a RuntimeError: what a caller catching RuntimeError
        still catches."""

        async def broken(*_args: Any) -> None:
            raise OSError("broken")

        builder = getattr(_builder(), f"with_on_{kind}")(broken, name="cb")
        builder.routes.with_route("/x", _ok)

        with pytest.raises(RuntimeError, match=f"{kind.title()} callback 'cb' failed"):
            await _get(_built(builder), "/x")

    @pytest.mark.asyncio
    async def test_a_failed_exception_callback_is_logged(self):
        error = OSError("broken")

        async def broken(request: Any, exc: Exception) -> None:
            raise error

        async def fails() -> None:
            raise ValueError("no")

        lg = MagicMock()
        builder = _builder().with_on_exception(broken).routes.with_route("/x", fails)

        with pytest.raises(ValueError, match="no"):
            await _get(_built(builder.done(), lg=lg), "/x")
        assert lg.error.call_args.kwargs["extra"]["exception"] is error

    @pytest.mark.asyncio
    async def test_every_exception_callback_runs_and_the_routes_error_wins(self):
        ran: list[str] = []

        async def fails() -> None:
            raise ValueError("no")

        builder = _builder().with_on_exception(_observer(ran, "a", True), name="a")
        builder.with_on_exception(_observer(ran, "b"))
        builder.routes.with_route("/x", fails)

        with pytest.raises(ValueError, match="no") as raised:
            await _get(_built(builder), "/x")
        assert ran == ["a", "b"]
        notes = getattr(raised.value, "__notes__", [])
        assert notes == ["Exception callback 'a' failed: OSError('a')"]

    @pytest.mark.asyncio
    async def test_a_response_callback_returning_none_is_refused_and_logged(self):
        async def forgets(request: Any, response: Any) -> None:
            return None

        lg = MagicMock()
        builder = _builder().with_on_response(forgets).routes.with_route("/x", _ok)

        with pytest.raises(CallbackError, match="returned None"):
            await _get(_built(builder.done(), lg=lg), "/x")
        extra = lg.error.call_args.kwargs["extra"]
        assert (extra["kind"], extra["callback"]) == ("Response", "forgets")

    @pytest.mark.asyncio
    async def test_an_exception_callback_does_not_see_a_response_callbacks_failure(
        self,
    ):
        seen: list[Exception] = []

        async def on_error(request: Any, exc: Exception) -> None:
            seen.append(exc)

        async def broken(request: Any, response: Any) -> Any:
            raise OSError("broken")

        builder = _builder().with_on_exception(on_error).with_on_response(broken)
        builder.routes.with_route("/x", _ok)

        with pytest.raises(CallbackError):
            await _get(_built(builder), "/x")
        assert seen == []


class TestSentCallbacks:
    @pytest.mark.asyncio
    async def test_a_sent_callback_sees_the_response_the_client_got(self):
        """A response callback's header included: it runs outside them."""
        seen: list[tuple[str, SentResponse]] = []

        async def sent(request: Any, response: SentResponse) -> None:
            seen.append((request.url.path, response))

        async def header(request: Any, response: Any) -> Any:
            response.headers["x-seen"] = "1"
            return response

        builder = _builder().with_on_response_sent(sent).with_on_response(header)
        builder.routes.with_route("/ok", _ok)

        got = await _get(_built(builder), "/ok")

        [(path, response)] = seen
        assert path == "/ok"
        assert response.status_code == 200
        assert response.headers["x-seen"] == "1"
        assert response.size == len(got.content)
        assert response.complete
        assert response.seconds >= 0

    @pytest.mark.asyncio
    async def test_a_sent_callback_times_the_response_not_its_background_task(
        self, fake_clock
    ):
        fake_clock.patch("appinfra.app.fastapi.runtime.app")
        seen: list[SentResponse] = []

        async def sent(request: Any, response: SentResponse) -> None:
            seen.append(response)

        async def later() -> None:  # async: a sync one runs in a worker thread
            fake_clock.sleep(1.0)  # the response went out before

        async def route() -> JSONResponse:
            return JSONResponse({}, background=BackgroundTask(later))

        builder = _builder().with_on_response_sent(sent)
        builder.routes.with_route("/x", route)

        began = fake_clock.monotonic()
        await _get(_built(builder), "/x")
        assert seen[0].seconds <= fake_clock.monotonic() - began - 1.0

    @pytest.mark.asyncio
    async def test_a_stream_cut_short_is_incomplete(self):
        seen: list[SentResponse] = []

        async def sent(request: Any, response: SentResponse) -> None:
            seen.append(response)

        builder = _builder().with_on_response_sent(sent)
        builder.routes.with_route("/s", _cut)

        with pytest.raises(ValueError, match="cut"):
            await _get(_built(builder), "/s")
        [response] = seen
        assert (response.size, response.complete) == (2, False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("handled", [False, True])
    async def test_an_unhandled_error_reaches_exception_callbacks_not_sent_ones(
        self, handled: bool
    ):
        """Starlette's 500, or a handler for Exception's response, goes out
        past the app's middleware."""
        ran: list[str] = []

        async def crash() -> None:
            raise ValueError("boom")

        async def busy(request: Any, exc: Exception) -> JSONResponse:
            return JSONResponse({}, status_code=503)

        builder = _builder().with_on_exception(_observer(ran, "exception"))
        builder.with_on_response_sent(_observer(ran, "sent"))
        routes = builder.routes.with_route("/x", crash)
        if handled:
            routes.with_exception_handler(Exception, busy)
        app = _built(builder)
        transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx2.AsyncClient(transport=transport, base_url="http://t") as c:
            response = await c.get("/x")

        assert response.status_code == (503 if handled else 500)
        assert ran == ["exception"]

    @pytest.mark.asyncio
    async def test_a_failed_sent_callback_is_named_and_logged(self):
        async def broken(*_args: Any) -> None:
            raise OSError("broken")

        lg = MagicMock()
        builder = _builder().with_on_response_sent(broken, name="cb")
        builder.routes.with_route("/x", _ok)

        with pytest.raises(CallbackError, match="Sent callback 'cb' failed"):
            await _get(_built(builder, lg=lg), "/x")
        extra = lg.error.call_args.kwargs["extra"]
        assert (extra["kind"], extra["callback"]) == ("Sent", "cb")

    @pytest.mark.asyncio
    async def test_every_sent_callback_runs_and_the_first_failure_is_raised(self):
        ran: list[str] = []
        builder = _builder().with_on_response_sent(_observer(ran, "a", True), name="a")
        builder.with_on_response_sent(_observer(ran, "b", True))
        builder.with_on_response_sent(_observer(ran, "c"))
        builder.routes.with_route("/x", _ok)

        with pytest.raises(CallbackError, match="Sent callback 'a' failed"):
            await _get(_built(builder), "/x")
        assert ran == ["a", "b", "c"]

    @pytest.mark.asyncio
    async def test_the_apps_error_outlives_a_failing_sent_callback(self):
        ran: list[str] = []
        builder = _builder().with_on_response_sent(_observer(ran, "x", True), name="x")
        builder.routes.with_route("/s", _cut)

        with pytest.raises(ValueError, match="cut") as raised:
            await _get(_built(builder), "/s")
        notes = getattr(raised.value, "__notes__", [])
        assert notes == ["Sent callback 'x' failed: OSError('x')"]


class TestTelemetry:
    def test_the_telemetry_config_is_passed(self):
        builder = _builder()
        builder._api.telemetry = {"logs": True, "metrics": False}
        with (
            patch("appinfra.app.fastapi.runtime.app.NATIVE_TELEMETRY", True),
            patch("appinfra.app.fastapi.runtime.app.FastAPI") as fastapi,
        ):
            _built(builder)

        assert fastapi.call_args.kwargs["telemetry"] == {"logs": True, "metrics": False}

    def test_a_fastapi_without_telemetry_gets_no_telemetry_arg(self):
        with (
            patch("appinfra.app.fastapi.runtime.app.NATIVE_TELEMETRY", False),
            patch("appinfra.app.fastapi.runtime.app.FastAPI") as fastapi,
        ):
            _built(_builder())

        assert "telemetry" not in fastapi.call_args.kwargs

    def test_a_telemetry_option_on_a_fastapi_without_telemetry_is_refused(self):
        builder = _builder()
        builder._api.telemetry = {"tracing": False}
        with (
            patch("appinfra.app.fastapi.runtime.app.NATIVE_TELEMETRY", False),
            patch("appinfra.app.fastapi.runtime.app.FastAPI") as fastapi,
            pytest.raises(ConfigError, match="needs FastAPI 0.142"),
        ):
            _built(builder)
        fastapi.assert_not_called()


def test_the_ipc_channel_answers_in_lifecycle_callbacks():
    """It is on app.state before the lifespan starts, and still answers in
    the shutdown callbacks."""
    got: list[str] = []

    async def up(app: Any) -> None:
        got.append(await app.state.ipc_channel.submit("up", timeout=5.0))

    async def down(app: Any) -> None:
        got.append(await app.state.ipc_channel.submit("down", timeout=5.0))

    async def main() -> None:
        inbox = Inbox(InboxConfig())

        async def answer() -> None:
            async for key, body in inbox:
                inbox.reply(key, body * 2)

        answering = asyncio.create_task(answer())
        builder = _builder().with_on_startup(up).with_on_shutdown(down)
        app = _built(builder, IPCChannel(inbox.client()))
        async with app.router.lifespan_context(app):
            assert got == ["upup"]
        inbox.close()
        await answering

    asyncio.run(main())
    assert got == ["upup", "downdown"]
