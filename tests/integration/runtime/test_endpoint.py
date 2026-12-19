# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Two endpoints of one link, in one process: calls from one on a Chan homed
at the other, as a proxy makes them."""

from __future__ import annotations

import asyncio
import pickle
import queue
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Chan
from appinfra.runtime.chan import ClosedError
from appinfra.runtime.chan import codec as codec_module
from appinfra.runtime.chan import io as io_module
from appinfra.runtime.chan import waiter as waiter_module
from appinfra.runtime.chan.endpoint import Endpoint, _answered_soon
from appinfra.runtime.chan.io import IO
from appinfra.runtime.chan.link import Control, link, pack
from appinfra.runtime.chan.waits import watched_by
from tests.helpers.rt_io import NO_CONTROLS, PEER, own_peers, running_io
from tests.helpers.wait import wait_until

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 5.0


@dataclass
class Pair:
    """The home's endpoint, with a Chan registered there, and the caller's."""

    home: Endpoint
    caller: Endpoint
    chan: Chan[Any]
    object_id: int
    caller_lg: MagicMock


@pytest.fixture
def pair() -> Iterator[Pair]:
    """Both endpoints on one rt-io, as two processes' would each be on
    theirs: a test that holds rt-io in a payload holds both sides."""
    with running_io() as io:
        near, far = link()
        caller_lg = MagicMock()
        home = Endpoint(MagicMock(), io, near, NO_CONTROLS, own_peers(io), PEER)
        caller = Endpoint(caller_lg, io, far, NO_CONTROLS, own_peers(io), PEER)
        chan: Chan[Any] = Chan(1)
        yield Pair(home, caller, chan, home.home.register(chan), caller_lg)
        caller.close()
        home.close()


class TestCall:
    def test_a_send_and_a_recv_reach_the_home_chan(self, pair: Pair) -> None:
        pair.caller.call(pair.object_id, "send", ({"x": [1]},), DUE)
        assert pair.chan.recv(timeout=0) == {"x": [1]}
        pair.chan.send(8)
        assert pair.caller.call(pair.object_id, "recv", (), DUE) == 8

    def test_a_posted_call_is_not_answered(self, pair: Pair) -> None:
        """Its sender does not wait: only the call after it gets a Result."""
        answered: list[int] = []
        settle = pair.caller._settle  # Private: every Result goes through it
        pair.caller._settle = lambda r: (answered.append(r.call_id), settle(r))[1]  # type: ignore[method-assign]
        pair.caller.post(pair.object_id, "send", (7,))
        assert pair.caller.call(pair.object_id, "len", (), DUE) == 1
        assert len(answered) == 1 and answered[0] > 0

    def test_a_call_is_written_by_its_caller_unless_a_frame_waits_ahead(
        self, pair: Pair
    ) -> None:
        """Behind a posted frame it is queued too: they arrive in order."""
        queued: list[Any] = []
        held = threading.Event()  # rt-io sends nothing until both are queued
        post = pair.caller._post  # Private: every frame queued goes through it

        def record(frame: Any) -> None:
            queued.append(frame)
            post(frame)
            if len(queued) == 2:
                held.set()

        pair.caller._post = record  # type: ignore[method-assign]
        assert pair.caller.call(pair.object_id, "len", (), DUE) == 0
        assert queued == []
        pair.caller._io.call_soon(lambda: held.wait(DUE))
        pair.caller.post(pair.object_id, "send", (7,))
        assert pair.caller.call(pair.object_id, "len", (), DUE) == 1
        assert [type(f).__name__ for f in queued] == ["Call", "Call"]

    def test_each_thread_s_values_arrive_in_the_order_it_sent_them(
        self, pair: Pair
    ) -> None:
        """Threads at once on one link, each posting some values and sending
        others: a sent one is written by its thread, a posted one by rt-io."""
        threads, count = 6, 400
        chan: Chan[tuple[int, int]] = Chan(None)
        object_id = pair.home.home.register(chan)

        def produce(thread: int) -> None:
            for i in range(count):
                if (i + thread) % 3:  # runs of posts, a send between them
                    pair.caller.post(object_id, "send", ((thread, i),))
                else:
                    pair.caller.call(object_id, "send", ((thread, i),), DUE)

        producers = [
            threading.Thread(target=produce, args=(t,)) for t in range(threads)
        ]
        for producer in producers:
            producer.start()
        got: dict[int, list[int]] = {t: [] for t in range(threads)}
        for _ in range(threads * count):
            thread, i = chan.recv(timeout=DUE)
            got[thread].append(i)
        for producer in producers:
            producer.join(DUE)
        assert not any(producer.is_alive() for producer in producers)
        assert got == {t: list(range(count)) for t in range(threads)}

    def test_an_error_at_the_home_is_raised_by_the_caller(self, pair: Pair) -> None:
        with pytest.raises(TimeoutError):
            pair.caller.call(pair.object_id, "recv", (), 0)

    def test_one_the_home_answers_at_once_is_not_told_of_as_a_wait(
        self, pair: Pair, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """However long its answer takes."""
        monkeypatch.setattr(waiter_module, "_BRIEF", 0.0)
        watching = MagicMock()
        with watched_by(watching):
            assert pair.caller.call(pair.object_id, "len", (), DUE) == 0
            with pytest.raises(TimeoutError):
                pair.caller.call(pair.object_id, "recv", (), 0)
            with pytest.raises(TimeoutError):
                asyncio.run(pair.caller.acall(pair.object_id, "recv", (), 0))
        assert watching.mock_calls == []

    @pytest.mark.parametrize(
        ("op", "timeout", "soon"),
        [
            ("len", None, True),
            ("recv", 0, True),
            ("recv", 0.01, True),
            ("recv", 0.02, False),
            ("recv", None, False),
        ],
    )
    def test_one_with_a_brief_timeout_counts_as_answered_at_once(
        self, op: str, timeout: float | None, soon: bool
    ) -> None:
        """The home times it: the wait for its answer here has no timeout."""
        assert _answered_soon(op, timeout) is soon

    def test_one_posted_waits_for_no_lock(self, pair: Pair) -> None:
        """A garbage collection may post one on a thread that holds the link's."""
        post = threading.Thread(
            target=pair.caller.post,
            args=(pair.object_id, "send", (7,)),
            daemon=True,
        )
        with pair.caller._lock:
            post.start()
            post.join(DUE)
            assert not post.is_alive()
        assert pair.chan.recv(timeout=DUE) == 7

    def test_arguments_that_cannot_be_encoded_fail_at_the_caller(
        self, pair: Pair
    ) -> None:
        with pytest.raises(TypeError):
            pair.caller.call(pair.object_id, "send", (threading.Lock(),), DUE)
        assert pair.caller.call(pair.object_id, "len", (), DUE) == 0

    def test_an_error_that_cannot_be_rebuilt_here_still_ends_the_call(
        self, pair: Pair
    ) -> None:
        """Raised at the home by the decoding of the arguments, the error
        cannot be rebuilt at the caller: the call still ends, with an error
        naming it, and is not left waiting for a Result that never comes."""

        async def main() -> Any:
            call = pair.caller.acall(pair.object_id, "send", (_RaisesBad(),), DUE)
            return await asyncio.wait_for(call, DUE)

        with pytest.raises(RuntimeError, match="cannot be decoded") as raised:
            asyncio.run(main())
        assert isinstance(raised.value.__cause__, TypeError)  # _BadError's rebuild

    def test_an_error_whose_decoding_fails_unprintably_still_ends_the_call(
        self, pair: Pair
    ) -> None:
        """The failure to rebuild the error cannot be printed: the call ends
        with the RuntimeError, naming that failure by its type."""
        with pytest.raises(
            RuntimeError, match="cannot be decoded here: _UnprintableError$"
        ):
            pair.caller.call(pair.object_id, "send", (_RaisesRebuildsBadly(),), DUE)

    def test_a_call_awaited_on_the_loop(self, pair: Pair) -> None:
        async def main() -> Any:
            await pair.caller.acall(pair.object_id, "send", (7,), DUE)
            return await pair.caller.acall(pair.object_id, "recv", (), DUE)

        assert asyncio.run(main()) == 7

    def test_a_cancelled_call_loses_no_value(self, pair: Pair) -> None:
        """Cancelled while parked, with a value handed to it or not: the
        value ends in the Chan, given back if its Result came."""

        async def main() -> None:
            waiting = asyncio.create_task(
                pair.caller.acall(pair.object_id, "recv", (), None)
            )
            await asyncio.sleep(0)  # the task posts its call
            await pair.caller.acall(pair.object_id, "len", (), DUE)  # parked now
            # Handed to the parked call at once (timeout=0: on the loop's
            # thread); its Result on its way
            pair.chan.send(7, timeout=0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting

        asyncio.run(main())
        assert pair.chan.recv(timeout=DUE) == 7

    def test_a_received_value_that_cannot_be_decoded_fails_alone(
        self, pair: Pair
    ) -> None:
        """Received for a caller that left, the value cannot be rebuilt on
        the reader: dropped and logged, while the link and the calls after it
        go on."""

        async def main() -> None:
            waiting = asyncio.create_task(
                pair.caller.acall(pair.object_id, "recv", (), None)
            )
            await asyncio.sleep(0)  # the task posts its call
            await pair.caller.acall(pair.object_id, "len", (), DUE)  # parked now
            pair.chan.send(_Undecodable(), timeout=0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting

        _rebuilding.clear()
        asyncio.run(main())
        # Decoded on the caller's reader: a Result read after it, settled after
        assert _rebuilding.wait(DUE)
        assert pair.caller.call(pair.object_id, "len", (), DUE) == 0
        extra = pair.caller_lg.error.call_args.kwargs["extra"]
        assert isinstance(extra["exception"], ValueError)


class _BadError(Exception):
    """An error pickle can write but not rebuild: its args lack *code*."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _raise_bad() -> Any:
    """Decoding a _RaisesBad: raises a _BadError."""
    raise _BadError("bad payload", 7)


class _RaisesBad:
    """Encodes, but its decoding raises a _BadError."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_raise_bad, ())


class _UnprintableError(Exception):
    """An error whose str() raises."""

    def __str__(self) -> str:
        raise ValueError("cannot be printed")


def _raise_unprintable() -> Any:
    """Decoding a _RebuildsBadlyError: raises an _UnprintableError."""
    raise _UnprintableError()


class _RebuildsBadlyError(Exception):
    """An error that crosses, but whose decoding raises an _UnprintableError."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_raise_unprintable, ())


def _raise_rebuilds_badly() -> Any:
    """Decoding a _RaisesRebuildsBadly: raises a _RebuildsBadlyError."""
    raise _RebuildsBadlyError()


class _RaisesRebuildsBadly:
    """Encodes, but its decoding raises a _RebuildsBadlyError."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_raise_rebuilds_badly, ())


_rebuilding = threading.Event()


def _rebuild() -> Any:
    """Decoding an _Undecodable: signals, then fails."""
    _rebuilding.set()
    raise ValueError("cannot be rebuilt")


class _Undecodable:
    """Encodes, but its decoding raises."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild, ())


_encoding = threading.Event()
_proceed = threading.Event()


class _SlowToEncode:
    """Its encoding signals, then waits until let go."""

    def __reduce__(self) -> tuple[Any, ...]:
        _encoding.set()
        _proceed.wait(DUE)
        return (_SlowToEncode, ())


_decoding = threading.Event()
_go_on = threading.Event()


def _rebuilt_slowly() -> None:
    """Decoding a _SlowToDecode: signals, then waits until let go."""
    _decoding.set()
    _go_on.wait(DUE)


class _SlowToDecode:
    """Encodes at once; its decoding holds the reader until let go."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuilt_slowly, ())


class TestEnd:
    def test_what_the_other_side_flushed_is_handled_before_the_end(
        self, pair: Pair
    ) -> None:
        """The caller posts a close, flushes, and closes its side; the home
        is still on an earlier frame: the close reaches the Chan all the
        same, before the link's end. The flush waits for rt-io, which the
        home's decoding holds here, as it holds both sides: on a thread."""
        _decoding.clear()
        _go_on.clear()
        pair.caller.post(pair.object_id, "send", (_SlowToDecode(),))
        assert _decoding.wait(DUE)  # rt-io holds the send
        pair.caller.post(pair.object_id, "close", ())
        flushed: list[bool] = []
        closer = threading.Thread(
            target=lambda: (flushed.append(pair.caller.flush()), pair.caller.close())
        )
        closer.start()
        _go_on.set()  # before or after the flush began: it waits either way
        closer.join(DUE)
        assert not closer.is_alive()
        assert flushed == [True]  # written before the close
        assert pair.home._conn.closed.wait(DUE)  # Private: the end read
        assert pair.chan.recv(timeout=0) is None  # the send, then the close
        with pytest.raises(ClosedError):
            pair.chan.recv(timeout=0)


class TestDrain:
    def test_a_stream_of_posts_does_not_hold_rt_io(self, pair: Pair) -> None:
        """Each frame sent posts one more, as callers on other threads that
        keep the outbox from emptying: a callback queued on rt-io behind the
        first drain still runs before the stream ends. Release frames, for an
        object the home does not hold: it drops them."""
        io = pair.caller._io  # Private: the rt-io both endpoints run on
        stream = 1_000
        sent: list[int] = []
        streamed, marked = threading.Event(), threading.Event()
        marked_at: list[int] = []
        send = pair.caller._send

        def send_and_post(frame: Any) -> None:
            send(frame)
            sent.append(1)
            if len(sent) < stream:
                pair.caller.release(999, 1)
            else:
                streamed.set()

        def start() -> None:  # on rt-io: the drain is queued ahead of the marker
            pair.caller.release(999, 1)
            io.call_soon(lambda: (marked_at.append(len(sent)), marked.set()))

        pair.caller._send = send_and_post  # type: ignore[method-assign]
        io.call_soon(start)
        assert marked.wait(DUE)
        assert streamed.wait(DUE)
        assert marked_at[0] < stream


class TestTooLong:
    """A payload longer than a frame can carry fails what it is for alone,
    not the link, and hands nothing over: a process Chan in it is not left
    registered at its home, where no Release would ever come for it. Frames
    made small here (1 KiB, payloads half that), as real ones are 1 GiB."""

    @pytest.fixture(autouse=True)
    def small_frames(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(io_module, "MAX_FRAME", 1024)
        monkeypatch.setattr(codec_module, "MAX_PAYLOAD", 512)

    def test_a_call_too_long_fails_its_caller(self, pair: Pair) -> None:
        mine: Chan[Any] = Chan(1)
        with pytest.raises(ValueError, match="exceeds"):
            pair.caller.call(
                pair.object_id, "send", ({"c": mine, "b": bytes(4096)},), DUE
            )
        assert id(mine) not in pair.caller.home._by_object  # Private
        assert pair.caller.call(pair.object_id, "len", (), DUE) == 0

    def test_a_result_too_long_fails_its_call(self, pair: Pair) -> None:
        homed: Chan[Any] = Chan(1)
        pair.chan.send({"c": homed, "b": bytes(4096)})
        with pytest.raises(Exception, match="exceeds"):
            pair.caller.call(pair.object_id, "recv", (), DUE)
        assert id(homed) not in pair.home.home._by_object  # Private
        assert pair.caller.call(pair.object_id, "len", (), DUE) == 0

    def test_a_frame_too_long_holds_none_behind_it(self, pair: Pair) -> None:
        """A control frame too long for the link, then a send, posted while
        rt-io is held, so one drain takes both: the frame is lost, the send
        still goes."""
        io = pair.caller._io  # Private: the rt-io both endpoints run on
        held, go = threading.Event(), threading.Event()
        io.call_soon(lambda: (held.set(), go.wait(DUE)))
        assert held.wait(DUE)
        pair.caller.send_control(bytes(4096))
        pair.caller.post(pair.object_id, "send", ("behind",))
        go.set()
        assert pair.chan.recv(timeout=DUE) == "behind"


class TestOpen:
    def test_an_endpoint_on_a_stopped_io_closes_its_end(self) -> None:
        """Nothing would serve the link: the endpoint raises, and its end is
        closed, so the other side sees the link end rather than wait."""
        near, far = link()
        stopped = IO(MagicMock())
        stopped.start()
        stopped.stop()
        with pytest.raises(ClosedError):
            Endpoint(MagicMock(), stopped, near, NO_CONTROLS, own_peers(stopped), PEER)
        with running_io() as io:
            other = Endpoint(MagicMock(), io, far, NO_CONTROLS, own_peers(io), PEER)
            assert other._conn.closed.wait(DUE)  # Private: the near end's close read
        with pytest.raises(ClosedError):
            other.call(1, "len", (), DUE)

    def test_an_endpoint_starts_no_thread_of_its_own(self) -> None:
        """Two endpoints made, a call timed out at a home, and both closed:
        no thread is started; rt-io serves the links and keeps the
        deadline."""
        with running_io() as io:
            before = set(threading.enumerate())
            near, far = link()
            home, caller = (
                Endpoint(MagicMock(), io, near, NO_CONTROLS, own_peers(io), PEER),
                Endpoint(MagicMock(), io, far, NO_CONTROLS, own_peers(io), PEER),
            )
            object_id = home.home.register(Chan(1))
            with pytest.raises(TimeoutError):
                caller.call(object_id, "recv", (), 0.01)
            during = set(threading.enumerate())
            caller.close()
            home.close()
        assert during == before


class TestClose:
    def test_an_answer_not_written_by_the_close_is_dropped(self, pair: Pair) -> None:
        """The home's Result is being encoded as its side closes: the close
        does not wait for it, and the caller's call raises ClosedError."""
        _encoding.clear()
        _proceed.clear()
        pair.chan.send(_SlowToEncode())

        def receive() -> None:
            try:
                got.append(pair.caller.call(pair.object_id, "recv", (), DUE))
            except BaseException as e:
                got.append(e)

        got: list[Any] = []
        receiver = threading.Thread(target=receive)
        receiver.start()
        assert _encoding.wait(DUE)  # taken at the home, its Result held
        pair.home.close()  # returns at once: rt-io is held by the encoding
        _proceed.set()
        receiver.join(DUE)
        assert len(got) == 1
        assert isinstance(got[0], ClosedError)

    def test_a_flush_after_the_close_returns_at_once(self, pair: Pair) -> None:
        pair.caller.close()
        flushed: list[bool] = []
        flusher = threading.Thread(target=lambda: flushed.append(pair.caller.flush()))
        flusher.start()
        flusher.join(DUE)
        assert not flusher.is_alive()
        assert flushed == [False]

    def test_a_flush_on_rt_io_is_refused(self, pair: Pair) -> None:
        raised: list[BaseException] = []
        done = threading.Event()

        def flush() -> None:
            try:
                pair.caller.flush()
            except RuntimeError as e:
                raised.append(e)
            done.set()

        pair.caller._io.call_soon(flush)  # Private: the rt-io it runs on
        assert done.wait(DUE)
        assert len(raised) == 1

    def test_a_flush_the_link_end_cuts_short_returns(self, pair: Pair) -> None:
        """rt-io is held, so the flush waits on its frames: the link's end,
        once rt-io goes on, ends that wait too, and the flush is False."""
        io = pair.caller._io  # Private: the rt-io both endpoints run on
        held, go = threading.Event(), threading.Event()
        io.call_soon(lambda: (held.set(), go.wait(DUE)))
        assert held.wait(DUE)
        pair.caller.post(pair.object_id, "send", ("unwritten",))
        flushed: list[bool] = []
        flusher = threading.Thread(target=lambda: flushed.append(pair.caller.flush()))
        flusher.start()
        assert wait_until(lambda: pair.caller._flushes)  # Private: it waits
        pair.caller.close()
        go.set()
        flusher.join(DUE)
        assert not flusher.is_alive()
        assert flushed == [False]

    def test_a_call_waiting_when_the_link_ends_raises_closed(self, pair: Pair) -> None:
        raised: list[BaseException] = []

        def wait() -> None:
            try:
                pair.caller.call(pair.object_id, "recv", (), None)
            except BaseException as e:
                raised.append(e)

        waiter = threading.Thread(target=wait)
        waiter.start()
        pair.home.close()  # the other side's end: the caller's reader sees EOF
        waiter.join(DUE)
        assert not waiter.is_alive()
        assert isinstance(raised[0], ClosedError)

    def test_a_call_after_the_close_raises_closed(self, pair: Pair) -> None:
        pair.caller.close()
        with pytest.raises(ClosedError):
            pair.caller.call(pair.object_id, "len", (), DUE)


class _Kept:
    """Controls that keep each control frame they get."""

    def __init__(self) -> None:
        self.frames: queue.SimpleQueue[object] = queue.SimpleQueue()

    def control(self, frame: object) -> None:
        self.frames.put(frame)

    def link_ended(self) -> None:
        """Nothing waits for the link."""


class TestControls:
    def test_a_control_frame_of_any_type_reaches_the_other_sides_controls(
        self,
    ) -> None:
        """What one side sends with send_control(), of whatever type, reaches
        the other side's controls as it was sent, in send order, both ways."""
        with running_io() as io:
            near, far = link()
            kept_near, kept_far = _Kept(), _Kept()
            a = Endpoint(MagicMock(), io, near, kept_near, own_peers(io), PEER)
            b = Endpoint(MagicMock(), io, far, kept_far, own_peers(io), PEER)
            a.send_control(("stop", 1))
            a.send_control({"n": 2})
            b.send_control("back")
            got = [kept_far.frames.get(timeout=DUE) for _ in range(2)]
            assert got == [("stop", 1), {"n": 2}]
            assert kept_near.frames.get(timeout=DUE) == "back"
            a.close()
            b.close()

    def test_a_frame_of_no_link_type_is_refused_and_the_link_goes_on(self) -> None:
        """Sent bare, not in a Control: it reaches no controls; the frame
        behind it does."""
        lg = MagicMock()
        io = IO(lg)
        io.start()
        try:
            near, far = link()
            kept = _Kept()
            endpoint = Endpoint(MagicMock(), io, near, kept, own_peers(io), PEER)
            raw = far.open(io, lambda conn, payload: None, lambda conn: None)
            raw.send(pickle.dumps(("stray", 1)))
            raw.send(pack(Control("after")))
            assert kept.frames.get(timeout=DUE) == "after"
            assert kept.frames.empty()
            raw.close()
            endpoint.close()
        finally:
            io.stop()
        (warned,) = [
            c for c in lg.warning.mock_calls if c.args[0] == "io callback failed"
        ]
        error = warned.kwargs["extra"]["exception"]
        assert str(error) == "unknown link frame: tuple"
