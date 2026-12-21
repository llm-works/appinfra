# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A proxy of a process Chan: two endpoints of one link in one process, the
Chan homed at one, its proxy at the other."""

from __future__ import annotations

import asyncio
import contextlib
import pickle
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Chan, Runtime, StoppedError, this_task, uninterrupted
from appinfra.runtime.chan import ClosedError, Recv, Send
from appinfra.runtime.chan.endpoint import Endpoint
from appinfra.runtime.chan.link import link
from appinfra.runtime.chan.proxy import _ChanProxy
from tests.helpers.rt_io import NO_CONTROLS, PEER, own_peers, running_io
from tests.helpers.runtime import local_config

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 5.0


@dataclass
class Homed:
    """A Chan at the home's endpoint, and its proxy at the caller's."""

    home: Endpoint
    caller: Endpoint
    chan: Chan[Any]
    proxy: _ChanProxy[Any]


@pytest.fixture
def homed() -> Iterator[Callable[[int | None], Homed]]:
    """Makes a Chan of the given capacity at a home, with its proxy; the
    links on one rt-io."""
    made: list[Homed] = []
    with running_io() as io:

        def make(capacity: int | None) -> Homed:
            near, far = link()
            home = Endpoint(MagicMock(), io, near, NO_CONTROLS, own_peers(io), PEER)
            caller = Endpoint(MagicMock(), io, far, NO_CONTROLS, own_peers(io), PEER)
            chan: Chan[Any] = Chan(capacity)
            object_id = home.home.register(chan)
            proxy: _ChanProxy[Any] = _ChanProxy(caller, object_id, chan._bounded())
            made.append(Homed(home, caller, chan, proxy))
            return made[-1]

        yield make
        for each in made:
            each.caller.close()
            each.home.close()


@pytest.fixture
def rt() -> Iterator[Runtime]:
    runtime = Runtime(MagicMock(), local_config())
    runtime.start()
    yield runtime
    runtime.cancel().join()


def _parked(chan: Chan[Any], receivers: int) -> bool:
    """Whether *receivers* receives wait at *chan*'s home before DUE: a call
    parks there after its frame crosses the link, which signals nothing
    here. The deadline is the failure path."""
    deadline = time.monotonic() + DUE
    while len(chan._state.receivers) != receivers:  # Private
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    """Run *fn* on a thread; its result, or the exception it raised, in the list."""
    out: list[Any] = []

    def run() -> None:
        try:
            out.append(fn())
        except BaseException as e:
            out.append(e)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, out


class TestThread:
    def test_a_send_reaches_the_home_and_a_recv_takes_from_it(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        h.proxy.send({"x": [1]}, timeout=DUE)
        assert h.chan.recv(timeout=0) == {"x": [1]}
        h.chan.send(8)
        assert h.proxy.recv(timeout=DUE) == 8

    def test_the_home_stores_a_copy_made_at_the_sender(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        value = [1]
        h.proxy.send(value, timeout=DUE)
        value.append(2)
        assert h.chan.recv(timeout=0) == [1]

    def test_a_value_that_cannot_cross_fails_at_the_sender(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        with pytest.raises(TypeError):
            h.proxy.send(threading.Lock(), timeout=DUE)
        assert len(h.chan) == 0

    def test_a_timeout_is_kept_at_the_home(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        with pytest.raises(TimeoutError):
            h.proxy.recv(timeout=0)
        h.proxy.send(1, timeout=DUE)
        with pytest.raises(TimeoutError):
            h.proxy.send(2, timeout=0)
        assert h.chan.recv(timeout=0) == 1
        assert len(h.chan) == 0  # the send that timed out stored nothing

    def test_with_no_buffer_a_send_waits_for_a_receiver(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(0)
        sender, sent = _in_thread(lambda: h.proxy.send(5, timeout=DUE))
        assert h.chan.recv(timeout=DUE) == 5
        sender.join(DUE)
        assert sent == [None]

    def test_with_no_buffer_a_recv_waits_for_a_sender(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(0)
        receiver, received = _in_thread(lambda: h.proxy.recv(timeout=DUE))
        h.chan.send(6, timeout=DUE)
        receiver.join(DUE)
        assert received == [6]

    def test_len_is_the_values_waiting_at_the_home(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(2)
        h.chan.send(1)
        h.chan.send(2)
        assert len(h.proxy) == 2

    def test_iteration_ends_once_closed_and_drained(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(2)
        h.chan.send(1)
        h.chan.send(2)
        h.chan.close()
        assert list(h.proxy) == [1, 2]


class TestClose:
    def test_a_close_through_the_proxy_closes_the_chan_at_its_home(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        h.proxy.close()
        with pytest.raises(ClosedError):  # made after the close: runs after it
            h.proxy.send(1, timeout=DUE)
        with pytest.raises(ClosedError):
            h.chan.send(1)

    def test_a_close_at_the_home_ends_a_waiting_recv(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        receiver, received = _in_thread(lambda: h.proxy.recv(timeout=None))
        h.chan.close()  # before the recv or after: closed and drained either way
        receiver.join(DUE)
        assert isinstance(received[0], ClosedError)

    def test_a_value_kept_through_the_proxy_lets_the_home_drain(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        """The proxy's caller keeps the value: its Taken reaches the home,
        and the closed Chan there is drained."""
        h = homed(1)
        h.chan.send(3)
        assert h.proxy.recv(timeout=DUE) == 3
        h.chan.close()
        with pytest.raises(ClosedError):  # once the Taken is read; else TimeoutError
            h.chan.recv(timeout=DUE)

    def test_a_value_a_loop_caller_left_comes_back_after_the_close(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        """The caller is cancelled after its Result came, before it resumed:
        the value is given back to the closed home, and a later receive there
        gets it. A receive at the home meanwhile does not wait for it."""
        h = homed(0)

        async def scenario() -> None:
            task = asyncio.create_task(h.proxy.arecv(DUE))
            await asyncio.to_thread(_parked, h.chan, 1)
            # From here the loop is not let go until the cancel: the task
            # cannot resume and keep its value
            h.chan.send(3, timeout=0)  # handed to the parked call
            deadline = time.monotonic() + DUE
            while h.caller._pending and time.monotonic() < deadline:  # Private
                time.sleep(0.001)  # its Result settles the call, off the loop
            h.chan.close()
            with pytest.raises(ClosedError):  # closed and empty for now
                h.chan.recv(timeout=0)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        # The Return crosses the link, which signals nothing here
        deadline = time.monotonic() + DUE
        while not len(h.chan) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert h.chan.recv(timeout=0) == 3

    def test_the_link_ending_closes_the_proxy(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        h.home.close()
        with pytest.raises(ClosedError):
            h.proxy.recv(timeout=DUE)
        h.proxy.close()  # idempotent, as a Chan's: nothing to raise


class TestLoop:
    def test_asend_and_arecv(self, homed: Callable[[int | None], Homed]) -> None:
        h = homed(1)

        async def main() -> Any:
            await h.proxy.asend("a", timeout=DUE)
            assert h.chan.recv(timeout=0) == "a"
            h.chan.send("b", timeout=0)  # the home's own Chan, on the loop's thread
            return await h.proxy.arecv(timeout=DUE)

        assert asyncio.run(main()) == "b"

    def test_async_iteration_ends_once_closed_and_drained(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(2)
        h.chan.send(1)
        h.chan.send(2)
        h.chan.close()

        async def main() -> list[Any]:
            return [value async for value in h.proxy]

        assert asyncio.run(main()) == [1, 2]

    def test_a_sync_call_is_refused_on_the_loop_even_without_waiting(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        """timeout=0 too: each waits for the home's answer on the link."""
        h = homed(1)
        h.chan.send(1)

        async def main() -> None:
            with pytest.raises(RuntimeError, match="await arecv"):
                h.proxy.recv(timeout=0)
            with pytest.raises(RuntimeError, match="await asend"):
                h.proxy.send(2, timeout=0)
            with pytest.raises(RuntimeError, match="thread"):
                len(h.proxy)

        asyncio.run(main())
        assert h.chan.recv(timeout=0) == 1
        assert len(h.chan) == 0

    def test_a_close_is_allowed_on_the_loop(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)

        async def main() -> None:
            h.proxy.close()
            with pytest.raises(ClosedError):
                await h.proxy.arecv(timeout=DUE)

        asyncio.run(main())


class TestStop:
    def test_a_stopped_task_still_drains_what_needs_no_wait(
        self, homed: Callable[[int | None], Homed], rt: Runtime
    ) -> None:
        """As on a local Chan: only a wait is refused, here at the home."""
        h = homed(2)
        h.chan.send("a")

        def drain() -> list[str]:
            stop = this_task().stop
            stop.set()
            h.proxy.send("b", stop=stop)  # room at the home: no wait
            got = [h.proxy.recv(stop=stop), h.proxy.recv(stop=stop)]
            try:
                h.proxy.recv(stop=stop)
            except StoppedError:
                got.append("stopped")
            return got

        assert rt.spawn(drain).wait(timeout=DUE) == ["a", "b", "stopped"]
        assert _parked(h.chan, receivers=0)

    def test_a_stopped_loop_task_still_drains(
        self, homed: Callable[[int | None], Homed], rt: Runtime
    ) -> None:
        """@uninterrupted, it has its stop only: a loop task cancelled
        leaves its calls instead."""
        h = homed(1)
        h.chan.send("a")

        @uninterrupted
        async def drain() -> list[str]:
            stop = this_task().stop
            stop.set()
            got = [await h.proxy.arecv(stop=stop)]
            try:
                await h.proxy.arecv(stop=stop)
            except StoppedError:
                got.append("stopped")
            return got

        assert rt.spawn(drain).wait(timeout=DUE) == ["a", "stopped"]
        assert _parked(h.chan, receivers=0)

    def test_a_waiting_task_ends_on_a_stop_and_leaves_the_home(
        self, homed: Callable[[int | None], Homed], rt: Runtime
    ) -> None:
        """StoppedError comes with the home's answer: the wait has left the
        home by then, and a value sent after it waits for the next receiver."""
        h = homed(1)
        t = rt.spawn(lambda: h.proxy.recv(stop=this_task().stop))
        assert _parked(h.chan, receivers=1)
        t.cancel()
        with pytest.raises(StoppedError):
            t.wait(timeout=DUE)
        assert not h.chan._state.receivers  # Private: no wait left, at once
        h.chan.send(1, timeout=0)
        assert h.proxy.recv(timeout=DUE) == 1

    def test_a_value_handed_over_before_the_stop_is_returned(
        self, homed: Callable[[int | None], Homed], rt: Runtime
    ) -> None:
        """The home decided the call first: its answer is the value, which
        the stopped call returns, not gives back."""
        h = homed(0)
        t = rt.spawn(lambda: h.proxy.recv(stop=this_task().stop))
        assert _parked(h.chan, receivers=1)
        h.chan.send(7, timeout=DUE)  # handed to the parked call
        t.cancel()
        assert t.wait(timeout=DUE) == 7
        assert len(h.chan) == 0


class TestRefused:
    def test_select_cannot_wait_on_a_proxy(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        with pytest.raises(TypeError, match="select"):
            Recv(h.proxy)
        with pytest.raises(TypeError, match="select"):
            Send(h.proxy, 1)

    def test_a_proxy_is_not_pickled(self, homed: Callable[[int | None], Homed]) -> None:
        h = homed(1)
        with pytest.raises(TypeError, match="over a link"):
            pickle.dumps(h.proxy)

    def test_a_negative_timeout_is_refused_before_the_call(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        with pytest.raises(ValueError):
            h.proxy.send(1, timeout=-1)
        with pytest.raises(ValueError):
            h.proxy.recv(timeout=-1)
        with pytest.raises(ValueError):
            asyncio.run(h.proxy.arecv(timeout=-1))
        assert len(h.chan) == 0


def _fails() -> None:
    raise ImportError("no such class here")


class _Undecodable:
    """Pickles, and fails to unpickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_fails, ())


class TestPost:
    """post() on a proxy: posted to the home, never answered."""

    def test_it_arrives_from_an_event_loops_thread(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        """Where send() is refused, timeout=0 too."""
        h = homed(None)

        async def posts() -> None:
            h.proxy.post(1)
            h.proxy.post(2)

        asyncio.run(posts())
        assert [h.chan.recv(timeout=DUE) for _ in range(2)] == [1, 2]

    def test_a_bounded_chan_refuses_it(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(1)
        with pytest.raises(TypeError, match="unbounded"):
            h.proxy.post(1)
        assert len(h.proxy) == 0  # a call after: nothing was posted before it

    def test_a_value_after_the_home_closed_is_dropped_untold(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(None)
        h.chan.close()
        h.proxy.post(1)
        assert len(h.proxy) == 0  # answered after the post: handled by then
        assert not h.home._lg.error.called  # Private: a closed Chan is no error

    def test_a_value_the_home_cannot_unpickle_is_dropped_and_logged(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(None)
        h.proxy.post(_Undecodable())
        assert len(h.proxy) == 0
        logged = h.home._lg.error  # Private
        assert logged.called
        assert "no such class" in str(logged.call_args.kwargs["extra"]["exception"])

    def test_a_value_that_does_not_pickle_raises_at_the_call(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(None)
        with pytest.raises(TypeError, match="pickle"):
            h.proxy.post(threading.Lock())
        assert len(h.proxy) == 0

    def test_an_ended_link_raises(self, homed: Callable[[int | None], Homed]) -> None:
        h = homed(None)
        h.caller.close()
        with pytest.raises(ClosedError):
            h.proxy.post(1)

    def test_an_ended_link_keeps_no_chan_of_the_value(
        self, homed: Callable[[int | None], Homed]
    ) -> None:
        h = homed(None)
        h.caller.close()
        with pytest.raises(ClosedError):
            h.proxy.post(Chan(None))
        assert not h.caller.home._objects  # Private: nothing left registered


def test_a_send_on_an_ended_link_keeps_no_chan_of_the_value(
    homed: Callable[[int | None], Homed],
) -> None:
    h = homed(None)
    h.caller.close()
    with pytest.raises(ClosedError):
        h.proxy.send(Chan(None), timeout=DUE)
    assert not h.caller.home._objects  # Private: nothing left registered
