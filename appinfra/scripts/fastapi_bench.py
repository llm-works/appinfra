#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Print the request rate and latencies of a FastAPI server in a subprocess, under
keep-alive load from client processes: a route answered in the subprocess, one
answered by this process over IPC, and one streamed from it. Beside them, the
same routes answered locally by a bare ASGI app and by a plain FastAPI app, each
on uvicorn alone: what of the cost is uvicorn's, FastAPI's and appinfra's.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import multiprocessing
import os
import platform
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Allow running from a source checkout without installing the package.
# Walk upward from the script to find the directory containing appinfra/.
_script_dir = Path(__file__).resolve().parent
for _ancestor in (_script_dir, *_script_dir.parents):
    if (_ancestor / "appinfra").is_dir():
        sys.path.insert(0, str(_ancestor))
        break

from fastapi import FastAPI, Request, Response  # noqa: E402
from starlette.responses import StreamingResponse  # noqa: E402

from appinfra.app import App, AppBuilder  # noqa: E402
from appinfra.app.fastapi import (  # noqa: E402
    Inbox,
    IPCStreamingResponse,
    SentResponse,
    Server,
    ServerBuilder,
    UvicornConfig,
)
from appinfra.log import Logger  # noqa: E402
from appinfra.runtime import Runtime, Target  # noqa: E402

# Seconds from spawning the clients to the start of the measured window: they
# start, connect and warm the server up meanwhile
_SETTLE = 1.0
# What the parent streams, per value
_CHUNK = b"x" * 64
# ANSI styles: the heading, the column heads, the legend
_TITLE, _BOLD, _MUTED = "1;96", "1", "2"


async def echo() -> str:
    """Answer in the subprocess."""
    return "ok"


async def work(request: Request) -> Any:
    """Answer with the parent's reply."""
    return await request.app.state.ipc_channel.submit("work")


async def stream(request: Request) -> IPCStreamingResponse:
    """Stream the parent's values."""
    values = request.app.state.ipc_channel.stream("stream")
    return IPCStreamingResponse(values, media_type="application/octet-stream")


async def _request_seen(request: Request) -> None:
    """A request callback that only looks."""


async def _failure_seen(request: Request, exc: Exception) -> None:
    """An exception callback that only looks."""


async def _sent_seen(request: Request, sent: SentResponse) -> None:
    """A sent callback that only looks."""


async def _response_kept(request: Request, response: Response) -> Response:
    """A response callback that keeps the response."""
    return response


# The routes of the appinfra server, in the order printed
_ROUTES: dict[str, Callable[..., Any]] = {
    "/echo": echo,
    "/work": work,
    "/stream": stream,
}
# The stacks measured, in the order printed: what each is, and its routes;
# without IPC, /work would be /echo
_STACKS = {
    "uvicorn": ("a bare ASGI app on uvicorn", ["/echo", "/stream"]),
    "FastAPI": ("a plain FastAPI app on uvicorn", ["/echo", "/stream"]),
    "appinfra": ("ServerBuilder's server, IPC to this process", list(_ROUTES)),
    "appinfra+watch": (
        "with a request, an exception and a sent callback",
        ["/echo", "/stream"],
    ),
    "appinfra+edit": ("with a response callback", ["/echo", "/stream"]),
}


@dataclass
class _Load:
    """What the clients of one route measured."""

    latencies: list[float]
    failed: int


def _answer(inbox: Inbox, chunks: int) -> None:
    """Reply to the subprocess's requests until the inbox is closed."""
    for key, request in inbox:
        if request == "work":
            inbox.reply(key, "ok")
            continue
        for i in range(chunks):
            inbox.reply(key, _CHUNK, final=i == chunks - 1)


async def _response(reader: asyncio.StreamReader) -> bool:
    """Read one HTTP/1.1 response; whether its status was 200."""
    head = (await reader.readuntil(b"\r\n\r\n")).lower()
    if b"transfer-encoding: chunked" in head:
        while True:
            line = await reader.readline()
            if not line.endswith(b"\n"):  # readline() returns what it has at EOF
                raise asyncio.IncompleteReadError(line, None)
            size = int(line.split(b";")[0], 16)
            await reader.readexactly(size + 2)  # its data and CRLF
            if size == 0:
                break
    else:
        start = head.index(b"content-length:") + len(b"content-length:")
        await reader.readexactly(int(head[start : head.index(b"\r\n", start)]))
    return head[9:12] == b"200"


async def _connection(port: int, path: str, window: tuple[float, float]) -> _Load:
    """Send requests on one connection, each after the last one's response,
    until the window ends; what completed within it."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    request = f"GET {path} HTTP/1.1\r\nHost: bench\r\n\r\n".encode()
    load = _Load([], 0)
    try:
        while time.time() < window[1]:
            sent = time.time()
            writer.write(request)
            try:
                ok = await _response(reader)
            except (asyncio.IncompleteReadError, ConnectionError):
                load.failed += 1  # the server dropped the connection
                break
            done = time.time()
            if sent < window[0] or done > window[1]:
                continue
            if ok:
                load.latencies.append(done - sent)
            else:
                load.failed += 1
    finally:
        writer.close()
    return load


def _client(
    port: int, path: str, connections: int, window: tuple[float, float]
) -> _Load:
    """In a client process: load *path* over *connections* through *window*."""

    async def run() -> list[_Load]:
        return await asyncio.gather(
            *(_connection(port, path, window) for _ in range(connections))
        )

    loads = asyncio.run(run())
    return _Load([t for x in loads for t in x.latencies], sum(x.failed for x in loads))


def _load(rt: Runtime, port: int, path: str, args: argparse.Namespace) -> _Load:
    """Load *path* from the client processes for --duration seconds."""
    start = time.time() + _SETTLE
    window = (start, start + args.duration)
    share, extra = divmod(args.connections, args.clients)
    tasks = [
        rt.spawn(
            _client,
            port,
            path,
            share + (i < extra),
            window,
            name=f"client-{i}",
            target=Target.ISOLATED,
        )
        for i in range(min(args.clients, args.connections))
    ]
    loads = [task.wait(timeout=window[1] - time.time() + 60.0) for task in tasks]
    return _Load([t for x in loads for t in x.latencies], sum(x.failed for x in loads))


def _server(lg: Logger, max_pending: int, stack: str) -> Server:
    """The server of *stack*: its routes on an OS-picked port, with IPC."""
    builder = ServerBuilder(lg, "bench").with_host("127.0.0.1").with_port(0)
    if stack == "appinfra+watch":
        builder.with_on_request(_request_seen).with_on_exception(_failure_seen)
        builder.with_on_response_sent(_sent_seen)
    elif stack == "appinfra+edit":
        builder.with_on_response(_response_kept)
    routes = builder.routes
    for path, handler in _ROUTES.items():
        routes.with_route(path, handler)
    ipc = routes.done().subprocess.with_ipc().with_max_pending(max_pending)
    return ipc.done().build()


def _bare_app(chunks: int) -> Callable[..., Any]:
    """An ASGI app, no framework: /stream streams *chunks* values, any other
    path answers "ok"."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        start = {"type": "http.response.start", "status": 200}
        if scope["path"] != "/stream":
            json = [(b"content-type", b"application/json"), (b"content-length", b"4")]
            await send(start | {"headers": json})
            await send({"type": "http.response.body", "body": b'"ok"'})
            return
        await send(
            start | {"headers": [(b"content-type", b"application/octet-stream")]}
        )
        for _ in range(chunks):
            await send(
                {"type": "http.response.body", "body": _CHUNK, "more_body": True}
            )
        await send({"type": "http.response.body", "body": b""})

    return app


def _fastapi_app(chunks: int) -> FastAPI:
    """A plain FastAPI app: /echo, and /stream of *chunks* values made here."""

    async def values() -> AsyncIterator[bytes]:
        for _ in range(chunks):
            yield _CHUNK

    async def local_stream() -> StreamingResponse:
        return StreamingResponse(values(), media_type="application/octet-stream")

    app = FastAPI()
    app.add_api_route("/echo", echo)
    app.add_api_route("/stream", local_stream)
    return app


def _serve(stack: str, port: int, chunks: int) -> None:
    """In a process of its own: serve *stack*'s app on uvicorn, set as the
    appinfra server sets it."""
    import uvicorn

    app = _bare_app(chunks) if stack == "uvicorn" else _fastapi_app(chunks)
    kwargs = UvicornConfig().to_uvicorn_kwargs()
    uvicorn.run(app, host="127.0.0.1", port=port, lifespan="off", **kwargs)


def _wait_serving(port: int, server: multiprocessing.process.BaseProcess) -> None:
    """Return once *server* accepts connections on *port*."""
    deadline = time.monotonic() + 30.0
    while server.is_alive() and time.monotonic() < deadline:
        with contextlib.suppress(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1.0).close()
            return
        time.sleep(0.05)  # nothing signals that uvicorn listens
    raise RuntimeError(f"no server on port {port}")


def _plain(
    lg: Logger, rt: Runtime, stack: str, args: argparse.Namespace
) -> dict[str, _Load]:
    """Serve *stack* on uvicorn alone, in a process of its own, and load its routes."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    context = multiprocessing.get_context("spawn")
    server = context.Process(target=_serve, args=(stack, port, args.chunks))
    server.start()
    try:
        _wait_serving(port, server)
        return _routes(lg, rt, port, stack, args)
    finally:
        server.terminate()
        server.join()


def _routes(
    lg: Logger, rt: Runtime, port: int, stack: str, args: argparse.Namespace
) -> dict[str, _Load]:
    """Load each route of *stack*, served on *port*, in turn."""
    loads = {}
    for path in _STACKS[stack][1]:
        lg.info("measuring", extra={"stack": stack, "route": path})
        loads[path] = _load(rt, port, path, args)
    return loads


def _appinfra(
    lg: Logger, rt: Runtime, stack: str, args: argparse.Namespace
) -> dict[str, _Load]:
    """Start *stack*'s server, answer its IPC here, and load its routes."""
    server = _server(lg, max(4 * args.connections, 100), stack)
    server.start_subprocess()
    inbox = server.inbox
    assert inbox is not None  # with_ipc()
    for _ in range(args.repliers):
        threading.Thread(target=_answer, args=(inbox, args.chunks), daemon=True).start()
    try:
        return _routes(lg, rt, server.port, stack, args)
    finally:
        server.stop()
        inbox.close()


def _positive(value: str) -> int:
    """An argparse type: an integer of at least 1."""
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {count}")
    return count


def _seconds(value: str) -> float:
    """An argparse type: a finite number of seconds above 0."""
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(f"must be above 0 and finite, got {value}")
    return seconds


class Bench(App):
    """The benchmark, as the app's one command."""

    def add_args(self) -> None:
        """The standard arguments, and the load."""
        super().add_args()
        add = self.parser.add_argument
        add("-c", "--connections", type=_positive, default=64, help="in all")
        add("-k", "--clients", type=_positive, default=4, help="client processes")
        add("-d", "--duration", type=_seconds, default=2.0, help="seconds per route")
        add("--chunks", type=_positive, default=16, help="values per /stream")
        add(
            "-r",
            "--repliers",
            type=_positive,
            default=1,
            help="threads replying from server.inbox",
        )
        add("--no-color", action="store_true", help="plain text, no colors")
        add(
            "-s",
            "--stack",
            action="append",
            choices=list(_STACKS),
            help="a stack to measure, repeatable (default: all)",
        )

    def run_no_tool(self) -> int:
        """Load each stack's routes in turn, and print the numbers."""
        a = self.args
        assert a is not None  # parsed before the command runs
        results = {}
        with Runtime(self.lg) as rt:
            for s in [s for s in _STACKS if a.stack is None or s in a.stack]:
                plain = s in ("uvicorn", "FastAPI")
                measure = _plain if plain else _appinfra
                results[s] = measure(self.lg, rt, s, a)
        _report(a, results, _use_color(a.no_color))
        return 0


def _use_color(no_color: bool) -> bool:
    """Color on a terminal unless --no-color or NO_COLOR (https://no-color.org/)."""
    return not no_color and not os.environ.get("NO_COLOR") and sys.stdout.isatty()


def _ms(latencies: list[float], q: float) -> str:
    """The *q* quantile of sorted *latencies*, in milliseconds."""
    if not latencies:
        return "—"
    return f"{latencies[min(len(latencies) - 1, int(q * len(latencies)))] * 1e3:.2f}"


def _report(
    args: argparse.Namespace, results: dict[str, dict[str, _Load]], color: bool
) -> None:
    """Print a row per stack and route: its rate, latencies and failed requests."""
    paint = _painter(color)
    python = f"{platform.python_implementation()} {platform.python_version()}"
    title = (
        f"● {args.connections} connections from {args.clients} client processes,"
        f" {args.duration:g} s per route, {args.repliers} replier thread(s); {python}"
    )
    print(f"\n{paint(title, _TITLE)}\n")
    heads = ["req/s", "p50 ms", "p99 ms", "max ms", "failed"]
    print(f"  {'':<16}" + paint("".join(f"{h:>10}" for h in heads), _BOLD))
    for stack, loads in results.items():
        print(f"  {paint(stack, _BOLD)}")
        for path, load in loads.items():
            latencies = sorted(load.latencies)
            rate = len(latencies) / args.duration
            cells = [f"{rate:,.0f}", _ms(latencies, 0.5), _ms(latencies, 0.99)]
            cells += [_ms(latencies, 1.0), f"{load.failed:,}"]
            print(f"    {path:<14}" + "".join(f"{c:>10}" for c in cells))
        print()
    _legend(args, paint)


def _painter(color: bool) -> Callable[[str, str], str]:
    """Style text in an ANSI style, or leave it plain."""

    def paint(text: str, style: str) -> str:
        return f"\033[{style}m{text}\033[0m" if color else text

    return paint


def _legend(args: argparse.Namespace, paint: Callable[[str, str], str]) -> None:
    """Print what each stack and route is."""
    notes = [(stack, text) for stack, (text, _) in _STACKS.items()]
    notes += [
        ("/echo", "answered where the app runs"),
        ("/work", "ipc.submit(), replied to by this process from server.inbox"),
        ("/stream", f"{args.chunks} values of {len(_CHUNK)} B each, made where the"),
        ("", "app runs; appinfra: ipc.stream(), from this process"),
        ("latency", "request sent to response read, at the client"),
    ]
    for label, note in notes:
        print(paint(f"  {label:<16}{note}", _MUTED))
    print()


app = (
    AppBuilder("fastapi_bench")
    .with_main_cls(Bench)
    .with_description("Request rate and latency of a FastAPI server over IPC")
    .logging(level="info")
    .cli(log_level=True, quiet=True)
    .build()
)


if __name__ == "__main__":
    sys.exit(app.main())
