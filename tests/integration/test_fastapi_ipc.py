# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A subprocess-mode server's IPC: its routes submit to the parent, which
takes each request from server.inbox and replies by its key."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import requests

from appinfra.log import Logger
from appinfra.runtime import Inbox, Runtime
from tests.helpers.crash import crash
from tests.helpers.http import wait_ready
from tests.helpers.wait import wait_until


def _fastapi_available() -> bool:
    try:
        from appinfra.app.fastapi.runtime.app import FASTAPI_AVAILABLE

        return FASTAPI_AVAILABLE
    except ImportError:
        return False


if not _fastapi_available():
    pytest.skip("FastAPI not available (may be shadowed)", allow_module_level=True)

from starlette.requests import Request  # noqa: E402  # after the skip: FastAPI's

from appinfra.app.fastapi import IPCStreamingResponse  # noqa: E402
from tests.helpers.runtime import local_config  # noqa: E402

NAME = "test-ipc"

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 10.0


# The child runs these by name: module level, as the spawn method needs


def _ping_handler() -> dict[str, str]:
    return {"status": "ok"}


async def _echo_handler(data: str, request: Request) -> dict[str, Any]:
    ipc = request.app.state.ipc_channel
    return {"result": await ipc.submit(data, timeout=DUE)}


async def _stream_handler(data: str, request: Request) -> dict[str, Any]:
    ipc = request.app.state.ipc_channel
    return {"values": [value async for value in ipc.stream(data, timeout=DUE)]}


async def _live_handler(data: str, request: Request) -> IPCStreamingResponse:
    """Sends each value the parent replies with as it comes."""
    ipc = request.app.state.ipc_channel
    return IPCStreamingResponse(ipc.stream(data, timeout=DUE))


async def _failing_handler(data: str, request: Request) -> dict[str, Any]:
    """Names what ended its wait, if anything did."""
    try:
        return {"result": await request.app.state.ipc_channel.submit(data)}
    except Exception as e:
        return {"error": type(e).__name__}


async def _impatient_handler(data: str, request: Request) -> dict[str, Any]:
    """Gives up at once: the parent has not received the request yet."""
    try:
        await request.app.state.ipc_channel.submit(data, timeout=0)
    except TimeoutError:
        return {"timed_out": True}
    return {"timed_out": False}


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(Logger(NAME), local_config())
    runtime.start()
    yield runtime
    runtime.cancel(10.0).join()


Answer = Callable[[Inbox, Any, str], None]


def _echo(inbox: Inbox, key: Any, data: str) -> None:
    inbox.reply(key, f"processed:{data}")


def _spell(inbox: Inbox, key: Any, data: str) -> None:
    """Each letter a value; the last ends the route's stream."""
    for at, letter in enumerate(data):
        inbox.reply(key, letter, final=at == len(data) - 1)


class _Serving:
    """The parent's side on a thread: every request handed to *answer*,
    until the inbox is closed."""

    def __init__(self, inbox: Inbox, answer: Answer):
        self._inbox = inbox
        self._answer = answer
        self._thread = threading.Thread(target=self._run)
        self._thread.start()

    def _run(self) -> None:
        for key, data in self._inbox:
            self._answer(self._inbox, key, data)

    def close(self) -> None:
        self._inbox.close()
        self._thread.join(DUE)
        assert not self._thread.is_alive()


def _start(rt: Runtime, restart_delay: float = 1.0, **subprocess: Any) -> Any:
    """A started subprocess-mode server in *rt*; *subprocess* are with_*()
    settings of the subprocess facet, by name."""
    from appinfra.app.fastapi.builder.server import ServerBuilder

    facet = (
        ServerBuilder(Logger(NAME), NAME)
        .with_host("127.0.0.1")
        .with_port(0)
        .with_restart_delay(restart_delay)
        .routes.with_route("/ping", _ping_handler, methods=["GET"])
        .with_route("/echo/{data}", _echo_handler, methods=["GET"])
        .with_route("/stream/{data}", _stream_handler, methods=["GET"])
        .with_route("/live/{data}", _live_handler, methods=["GET"])
        .with_route("/impatient/{data}", _impatient_handler, methods=["GET"])
        .with_route("/failing/{data}", _failing_handler, methods=["GET"])
        .done()
        .subprocess.with_ipc()
        .with_runtime(rt)
    )
    for setting, value in subprocess.items():
        getattr(facet, f"with_{setting}")(value)
    server = facet.done().build()
    server.start_subprocess()
    wait_ready(f"http://127.0.0.1:{server.port}/ping", deadline_secs=DUE)
    return server


def _get(server: Any, path: str) -> requests.Response:
    return requests.get(f"http://127.0.0.1:{server.port}{path}", timeout=DUE)


class TestSubmit:
    def test_a_route_submits_and_the_parent_replies(self, rt: Runtime) -> None:
        server = _start(rt)
        serving = _Serving(server.inbox, _echo)
        try:
            resp = _get(server, "/echo/abc")
            assert resp.status_code == 200, resp.text
            assert resp.json() == {"result": "processed:abc"}
        finally:
            server.stop(timeout=5.0)
            serving.close()

    def test_a_stream_ends_at_the_final_reply(self, rt: Runtime) -> None:
        server = _start(rt)
        serving = _Serving(server.inbox, _spell)
        try:
            resp = _get(server, "/stream/abc")
            assert resp.status_code == 200, resp.text
            assert resp.json() == {"values": ["a", "b", "c"]}
        finally:
            server.stop(timeout=5.0)
            serving.close()

    def test_a_request_its_route_gave_up_on_holds_up_no_other(
        self, rt: Runtime
    ) -> None:
        """Given to the parent or not, the next request gets its reply."""
        server = _start(rt)
        try:
            # Nobody answers yet: an answer already there would be in time
            assert _get(server, "/impatient/abc").json() == {"timed_out": True}
            serving = _Serving(server.inbox, _echo)
            try:
                got = _get(server, "/echo/next").json()
                assert got == {"result": "processed:next"}
                assert wait_until(lambda: server.inbox.pending_count == 0, DUE)
            finally:
                serving.close()
        finally:
            server.stop(timeout=5.0)

    def test_many_requests_answered_from_several_threads(self, rt: Runtime) -> None:
        """Each route gets its own reply, though all share one Chan back."""
        server = _start(rt)
        inbox = server.inbox
        got: dict[int, Any] = {}

        def ask(i: int) -> None:
            got[i] = _get(server, f"/echo/{i}").json()

        def answer(taken: list[tuple[Any, str]]) -> None:
            for key, data in taken:
                _echo(inbox, key, data)

        askers = [threading.Thread(target=ask, args=(i,)) for i in range(32)]
        for asker in askers:
            asker.start()
        try:
            taken = [inbox.recv(timeout=DUE) for _ in askers]  # all in flight
            repliers = [
                threading.Thread(target=answer, args=(taken[at::4],)) for at in range(4)
            ]
            for replier in repliers:
                replier.start()
            _joined(*repliers, *askers)
            assert got == {i: {"result": f"processed:{i}"} for i in range(32)}
            assert inbox.pending_count == 0
        finally:
            server.stop(timeout=5.0)
            inbox.close()


class TestRuns:
    def test_a_stop_ends_a_route_waiting_for_its_reply(self, rt: Runtime) -> None:
        """Nobody answers, and the response timeout is far off: the stop
        itself fails the wait, and the route answers before the server ends."""
        server = _start(rt, response_timeout=600.0)
        got: list[requests.Response] = []
        asking = threading.Thread(target=lambda: got.append(_get(server, "/failing/x")))
        asking.start()
        try:
            server.inbox.recv(timeout=DUE)  # taken, never answered
        finally:
            server.stop(timeout=5.0)
            _joined(asking)
            server.inbox.close()
        assert [resp.json() for resp in got] == [{"error": "StoppedError"}]
        assert server.inbox.pending_count == 0

    @pytest.mark.parametrize("path", ["echo", "live"])
    def test_what_was_replied_before_a_stop_reaches_its_client(
        self, rt: Runtime, path: str
    ) -> None:
        """Every client's whole answer, the stop following the last reply at once."""
        server = _start(rt)
        inbox = server.inbox
        got: dict[int, str] = {}

        def ask(i: int) -> None:
            got[i] = _get(server, f"/{path}/{i}").text

        askers = [threading.Thread(target=ask, args=(i,)) for i in range(16)]
        for asker in askers:
            asker.start()
        taken = [inbox.recv(timeout=DUE) for _ in askers]  # all in flight
        if path == "live":
            for key, data in taken:
                for part in range(50):
                    assert inbox.reply(key, f"{data}.{part} ", final=False)
        for key, _ in taken:
            assert inbox.reply(key, "end")
        server.stop(timeout=5.0)
        _joined(*askers)
        if path == "echo":
            assert got == dict.fromkeys(range(16), '{"result":"end"}')
        else:
            parts = {
                i: "".join(f"{i}.{part} " for part in range(50)) for i in range(16)
            }
            assert got == {i: f"{text}end" for i, text in parts.items()}
        inbox.close()

    def test_a_restarted_server_reaches_the_same_requests(self, rt: Runtime) -> None:
        server = _start(rt, restart_delay=0.1)
        serving = _Serving(server.inbox, _echo)
        try:
            first = server.pid
            process = server.process
            assert process is not None
            crash(process)
            # A restart is a new child, its port known once it serves
            assert wait_until(
                lambda: server.pid not in (None, first) and server.port != 0, DUE
            )
            wait_ready(f"http://127.0.0.1:{server.port}/ping", deadline_secs=DUE)
            assert _get(server, "/echo/again").json() == {"result": "processed:again"}
        finally:
            server.stop(timeout=5.0)
            serving.close()


def _get_quietly(server: Any, path: str) -> None:
    """GET *path*, whatever becomes of it: for a request the test ends."""
    with contextlib.suppress(requests.RequestException):
        _get(server, path)


class TestInbox:
    """server.inbox: requests by key, replied to from anywhere, never waiting."""

    def test_one_producer_serves_many_streams_at_once(self, rt: Runtime) -> None:
        server = _start(rt)
        inbox = server.inbox
        got: dict[int, Any] = {}

        def ask(i: int) -> None:
            got[i] = _get(server, f"/stream/{i}abc").json()

        askers = [threading.Thread(target=ask, args=(i,)) for i in range(8)]
        for asker in askers:
            asker.start()
        try:
            taken = [inbox.recv(timeout=DUE) for _ in askers]  # all in flight
            for at in range(4):  # one value to each in turn
                for key, data in taken:
                    assert inbox.reply(key, data[at], final=False)
            for key, _ in taken:
                assert inbox.reply(key, "end")
            _joined(*askers)
            assert got == {i: {"values": [*f"{i}abc", "end"]} for i in range(8)}
            assert inbox.pending_count == 0
        finally:
            server.stop(timeout=5.0)
            inbox.close()

    def test_a_client_that_disconnects_ends_its_request(self, rt: Runtime) -> None:
        """A late reply to it does not reach another one, pending meanwhile."""
        server = _start(rt)
        inbox = server.inbox
        url = f"http://127.0.0.1:{server.port}/live/x"
        got: dict[str, Any] = {}
        asking = threading.Thread(
            target=lambda: got.update(_get(server, "/echo/other").json())
        )
        try:
            with requests.get(url, stream=True, timeout=DUE) as resp:
                key, _ = inbox.recv(timeout=DUE)
                gone = inbox.gone(key)
                assert inbox.reply(key, "first", final=False)
                chunks = resp.iter_content(chunk_size=None)  # disconnects if dropped
                assert next(chunks) == b"first"
                assert not gone.is_set()
            assert gone.wait(DUE)
            asking.start()
            other, _ = inbox.recv(timeout=DUE)
            assert not inbox.reply(key, "late")
            assert inbox.reply(other, "its own")
            _joined(asking)
            assert got == {"result": "its own"}
            assert wait_until(lambda: inbox.pending_count == 0, DUE)
        finally:
            server.stop(timeout=5.0)
            inbox.close()

    def test_a_client_that_stops_reading_holds_up_no_other(self, rt: Runtime) -> None:
        """Its route falls behind once the socket buffers are full: no reply to
        it waits, and past max_unread its request ends."""
        chunk = "x" * (1 << 20)
        server = _start(rt, max_unread=4 * len(chunk))
        inbox = server.inbox
        url = f"http://127.0.0.1:{server.port}/live/x"
        got: dict[str, Any] = {}
        asking = threading.Thread(
            target=lambda: got.update(_get(server, "/echo/other").json())
        )
        try:
            with requests.get(url, stream=True, timeout=DUE):  # never read
                slow, _ = inbox.recv(timeout=DUE)
                gone = inbox.gone(slow)
                sent = [inbox.reply(slow, chunk, final=False) for _ in range(64)]
                assert sent[:4] == [True] * 4 and not sent[-1]
                assert gone.is_set()
                asking.start()
                _answer_one(inbox)
                _joined(asking)
                assert got == {"result": "processed:other"}
                assert inbox.pending_count == 0
        finally:
            server.stop(timeout=5.0)
            inbox.close()

    def test_a_failed_request_raises_the_error_in_its_route(self, rt: Runtime) -> None:
        server = _start(rt)
        inbox = server.inbox
        got: dict[str, Any] = {}
        asking = threading.Thread(
            target=lambda: got.update(_get(server, "/failing/x").json())
        )
        asking.start()
        try:
            key, _ = inbox.recv(timeout=DUE)
            assert inbox.fail(key, LookupError("no such model"))
            _joined(asking)
            assert got == {"error": "LookupError"}
            assert inbox.pending_count == 0
        finally:
            server.stop(timeout=5.0)
            inbox.close()

    def test_the_requests_of_a_run_that_ended_end_with_it(self, rt: Runtime) -> None:
        """A submit() and a stream(), both taken: neither is replied to after."""
        server = _start(rt, restart_delay=0.1)
        inbox = server.inbox
        asking = [
            threading.Thread(target=_get_quietly, args=(server, path))
            for path in ("/failing/x", "/live/y")
        ]
        for asker in asking:
            asker.start()
        try:
            lost = [inbox.recv(timeout=DUE)[0] for _ in asking]
            first = server.pid
            process = server.process
            assert process is not None
            crash(process)
            assert wait_until(lambda: inbox.pending_count == 0, DUE)
            assert not any(inbox.reply(key, "late") for key in lost)
            assert wait_until(
                lambda: server.pid not in (None, first) and server.port != 0, DUE
            )
            wait_ready(f"http://127.0.0.1:{server.port}/ping", deadline_secs=DUE)
            serving = threading.Thread(target=_answer_one, args=(inbox,))
            serving.start()
            assert _get(server, "/echo/again").json() == {"result": "processed:again"}
            _joined(serving)
            assert inbox.pending_count == 0
        finally:
            server.stop(timeout=5.0)
            inbox.close()
            _joined(*asking)


def _answer_one(inbox: Any) -> None:
    """Take one request from *inbox*, and reply to it as _echo() does."""
    key, data = inbox.recv(timeout=DUE)
    inbox.reply(key, f"processed:{data}")


def _joined(*threads: threading.Thread) -> None:
    """Join each of *threads*; one still running at DUE fails the test."""
    for thread in threads:
        thread.join(DUE)
        assert not thread.is_alive(), f"{thread.name} did not end"
