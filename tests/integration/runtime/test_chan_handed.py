# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Chan handed to a third process: homed at A, handed on by main, used at B
over the link of A and B that main brokers. Three processes' links in one
process, on one rt-io: main's to A and to B, and A's to B as main makes it."""

from __future__ import annotations

import asyncio
import gc
import queue
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Chan, ChanClosedError, ChanReply, Promise
from appinfra.runtime.chan import chan as chan_module
from appinfra.runtime.chan import promise as promise_module
from appinfra.runtime.chan.endpoint import Endpoint
from appinfra.runtime.chan.io import IO
from appinfra.runtime.chan.link import link
from appinfra.runtime.chan.peers import MAIN, Peers
from appinfra.runtime.chan.proxy import _ChanProxy
from appinfra.runtime.chan.waiter import ThreadWaiter
from tests.helpers.rt_io import NO_CONTROLS, running_io
from tests.helpers.wait import wait_until

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 5.0
A, B = 1, 2  # the children's ids, as main's Peers numbers them


@dataclass
class Three:
    """Main, A and B, by their Peers and their links to main."""

    io: IO
    main: Peers
    a: Peers
    b: Peers
    a_main: Endpoint
    b_main: Endpoint

    def proxy(self, chan: Chan[Any]) -> _ChanProxy[Any]:
        """*chan*, homed at A, as B has it once main handed it on."""
        at_main = self.link(self.main, A).decode(self.a_main.encode(chan))
        user: _ChanProxy[Any] = self.b_main.decode(
            self.link(self.main, B).encode(at_main)
        )
        return user

    def link(self, peers: Peers, peer: int) -> Endpoint:
        """The link of *peers* to *peer*."""
        return cast(Endpoint, peers._links[peer])  # Private


def _child(io: IO, main: Peers, lg: Any) -> tuple[Peers, Endpoint]:
    """A child's Peers and its link to main, main's end made too."""
    child = main.new_id()
    near, far = link()
    Endpoint(MagicMock(), io, near, NO_CONTROLS, main, child)
    peers = Peers(io, child)
    return peers, Endpoint(lg, io, far, NO_CONTROLS, peers, MAIN, fds=True)


@pytest.fixture
def three() -> Iterator[Three]:
    with running_io() as io:
        main = Peers(io, MAIN)
        a, a_main = _child(io, main, MagicMock())
        b, b_main = _child(io, main, MagicMock())
        yield Three(io, main, a, b, a_main, b_main)


def _fails() -> None:
    raise ImportError("no such class here")


class Undecodable:
    """Pickles, and fails to unpickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_fails, ())


class TestLinks:
    def test_the_user_calls_the_home_over_their_own_link(self, three: Three) -> None:
        proxy = three.proxy(Chan(1))
        assert proxy._endpoint is three.link(three.b, A)  # Private
        assert wait_until(lambda: three.main.links() == {frozenset((A, B))})

    def test_a_chan_handed_twice_is_one_proxy(self, three: Three) -> None:
        chan: Chan[int] = Chan(1)
        assert three.proxy(chan) is three.proxy(chan)

    def test_both_asking_at_once_get_one_link(self, three: Three) -> None:
        got: queue.SimpleQueue[Any] = queue.SimpleQueue()
        three.io.call_soon(lambda: three.a.with_link(B, got.put))
        three.io.call_soon(lambda: three.b.with_link(A, got.put))
        ends = {got.get(timeout=DUE).peer, got.get(timeout=DUE).peer}
        assert ends == {A, B}
        assert wait_until(lambda: three.main.links() == {frozenset((A, B))})

    def test_a_link_to_no_process_is_none(self, three: Three) -> None:
        got: queue.SimpleQueue[Any] = queue.SimpleQueue()
        three.io.call_soon(lambda: three.b.with_link(99, got.put))
        assert got.get(timeout=DUE) is None

    def test_a_link_that_ended_is_made_again(self, three: Three) -> None:
        first = three.proxy(Chan(1))
        three.link(three.b, A).close()
        assert wait_until(lambda: A not in three.b._links)  # Private
        chan: Chan[int] = Chan(1)
        again = three.proxy(chan)
        assert again is not first
        again.send(3, timeout=DUE)
        assert chan.recv(0) == 3


class TestSenderGone:
    """Main hands B a Chan of A whose Hand to A it never writes, and its link
    to B ends with B's frames held behind the Await."""

    TOKEN = (MAIN, 999)

    def _held_then_cut(self, three: Three) -> Endpoint:
        """B's link to main, held on TOKEN and ended; A's question parked."""
        three.proxy(Chan(1))  # the link of A and B made
        three.link(three.main, B).awaiting(((A, self.TOKEN),))
        assert wait_until(lambda: three.b_main._held is not None)  # Private
        three.link(three.main, B).close()
        expected = three.a._expected  # Private
        assert wait_until(lambda: self.TOKEN in expected.get(MAIN, {}))
        return three.b_main

    def test_the_hand_never_comes_once_its_sender_has_gone(self, three: Three) -> None:
        held = self._held_then_cut(three)
        three.link(three.main, A).close()  # A has read main's last frame
        assert wait_until(lambda: held._held is None and held._closed)  # Private
        named = three.b._handed[self.TOKEN]  # Private
        assert named.error is not None and "gone" in named.error

    def test_a_hand_that_comes_after_the_question_names_it(self, three: Three) -> None:
        held = self._held_then_cut(three)
        chan: Chan[int] = Chan(1)
        object_id = three.a_main.home.register(chan)  # as main holds its proxy
        three.link(three.main, A).hand(object_id, B, self.TOKEN)
        assert wait_until(lambda: held._held is None and held._closed)  # Private
        assert three.b._handed[self.TOKEN].error is None  # Private
        assert not three.a._expected.get(MAIN)  # Private


class TestCalls:
    def test_values_go_both_ways(self, three: Three) -> None:
        chan: Chan[Any] = Chan(2)
        proxy = three.proxy(chan)
        proxy.send({"x": [1]}, timeout=DUE)
        assert chan.recv(0) == {"x": [1]}
        chan.send(2)
        assert proxy.recv(timeout=DUE) == 2

    def test_a_coroutine_uses_it(self, three: Three) -> None:
        chan: Chan[int] = Chan(1)
        proxy = three.proxy(chan)

        async def through() -> Any:
            await proxy.asend(3, timeout=DUE)
            return await proxy.arecv(timeout=DUE)

        assert asyncio.run(through()) == 3

    def test_a_timeout_takes_and_stores_nothing(self, three: Three) -> None:
        chan: Chan[int] = Chan(1)
        proxy = three.proxy(chan)
        with pytest.raises(TimeoutError):
            proxy.recv(timeout=0)
        chan.send(1)
        with pytest.raises(TimeoutError):
            proxy.send(2, timeout=0)
        assert (chan.recv(0), len(chan)) == (1, 0)

    def test_its_length_and_its_close_are_the_homes(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        chan.send(1)
        assert len(proxy) == 1
        proxy.close()
        assert proxy.recv(timeout=DUE) == 1
        with pytest.raises(ChanClosedError):
            proxy.recv(timeout=DUE)
        with pytest.raises(ChanClosedError):
            chan.send(2)

    def test_a_value_undecodable_fails_at_its_caller(self, three: Three) -> None:
        """The call alone: the next one runs."""
        chan: Chan[Any] = Chan(None)
        proxy = three.proxy(chan)
        with pytest.raises(ImportError):
            proxy.send(Undecodable(), timeout=DUE)
        chan.send(Undecodable())
        with pytest.raises(ImportError):
            proxy.recv(timeout=DUE)
        chan.send(1)
        assert proxy.recv(timeout=DUE) == 1

    def test_a_chan_in_a_value_goes_over_the_link(self, three: Three) -> None:
        outer: Chan[Chan[int]] = Chan(1)
        proxy = three.proxy(outer)
        mine: Chan[int] = Chan(1)
        proxy.send(mine, timeout=DUE)  # made at the user
        outer.recv(0).send(8, timeout=DUE)
        assert mine.recv(DUE) == 8

    def test_back_at_its_home_it_is_the_chan_itself(self, three: Three) -> None:
        outer: Chan[Chan[int]] = Chan(1)
        outside, inside = three.proxy(outer), Chan[int](1)
        outside.send(three.proxy(inside), timeout=DUE)
        assert outer.recv(0) is inside

    def test_released_by_its_user_its_home_lets_go_of_it(self, three: Three) -> None:
        proxy = three.proxy(Chan(1))
        proxy.send(1, timeout=DUE)
        home = three.link(three.a, B).home
        assert len(home._objects) == 1  # Private: held for the user
        del proxy

        def released() -> bool:
            gc.collect()
            return not home._objects

        assert wait_until(released)


class TestPost:
    @pytest.mark.parametrize("capacity", [None, 0, 2])
    def test_a_proxy_handed_on_is_bounded_as_its_chan(
        self, three: Three, capacity: int | None
    ) -> None:
        chan: Chan[int] = Chan(capacity)
        assert three.proxy(chan)._bounded() is chan._bounded()  # Private

    def test_a_post_reaches_the_home(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)

        async def posts() -> None:
            proxy.post(1)

        asyncio.run(posts())
        assert chan.recv(timeout=DUE) == 1

    def test_posts_and_a_close_arrive_in_order(self, three: Three) -> None:
        """The close posted last does not overtake the values posted before it."""
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        for i in range(500):
            proxy.post(i)
        proxy.close()
        assert [chan.recv(timeout=DUE) for _ in range(500)] == list(range(500))
        with pytest.raises(ChanClosedError):
            chan.recv(timeout=DUE)


class TestEnds:
    def test_a_receive_cancelled_takes_nothing(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)

        async def cancelled() -> None:
            receive = asyncio.ensure_future(proxy.arecv())
            assert await asyncio.to_thread(
                wait_until, lambda: len(chan._state.receivers) == 1
            )
            receive.cancel()
            with pytest.raises(asyncio.CancelledError):
                await receive

        asyncio.run(cancelled())
        assert wait_until(lambda: not chan._state.receivers)  # Private
        chan.send(7)
        assert chan.recv(0) == 7

    def test_a_value_its_receiver_left_behind_goes_back(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        chan.send(1)
        chan.send(2)
        waiter = ThreadWaiter()
        user = three.link(three.b, A)
        # Private: a receive answered as its caller leaves
        pending = user._start(proxy._object_id, "recv", (), None, waiter)
        assert waiter.wait(DUE)
        user.abandon(pending)
        assert wait_until(lambda: len(chan) == 2)
        assert [chan.recv(0), chan.recv(0)] == [1, 2]

    def test_the_users_end_leaves_the_values_to_others(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        user = three.link(three.b, A)
        user._start(proxy._object_id, "recv", (), None, ThreadWaiter())
        assert wait_until(lambda: len(chan._state.receivers) == 1)  # Private
        user.close()
        assert wait_until(lambda: not chan._state.receivers)
        chan.send(7)
        assert chan.recv(0) == 7

    def test_the_homes_end_closes_it_for_its_user(self, three: Three) -> None:
        chan: Chan[int] = Chan(None)
        proxy = three.proxy(chan)
        errors: list[BaseException] = []

        def receives() -> None:
            try:
                proxy.recv()
            except ChanClosedError as e:
                errors.append(e)

        receiving = threading.Thread(target=receives)
        receiving.start()
        assert wait_until(lambda: len(chan._state.receivers) == 1)  # Private
        three.link(three.a, B).close()
        receiving.join(DUE)
        assert len(errors) == 1
        with pytest.raises(ChanClosedError):
            proxy.send(1, timeout=DUE)


@pytest.mark.parametrize("bad, why", [(Undecodable, "no such class")])
class TestAnswersLost:
    def test_a_reply_is_answered_with_why(
        self, three: Three, bad: type[Any], why: str
    ) -> None:
        reply: ChanReply[Any] = ChanReply()
        copy = chan_module._rebuilt(three.proxy(reply._chan))  # Private: as it crosses
        copy.answer(bad())
        with pytest.raises(RuntimeError, match=f"could not be sent.*{why}"):
            reply.wait(DUE)

    def test_a_promise_is_settled_with_why(
        self, three: Three, bad: type[Any], why: str
    ) -> None:
        promise: Promise[Any] = Promise()
        copy = promise_module._rebuilt(three.proxy(promise._chan))
        copy.settle(bad())
        with pytest.raises(RuntimeError, match=f"could not be settled.*{why}"):
            promise.wait(DUE)
