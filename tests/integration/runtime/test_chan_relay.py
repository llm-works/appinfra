# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Chan used across two links: its home at the end of one, its user at the
end of the other, and the process between them relaying. All four endpoints
in one process."""

from __future__ import annotations

import asyncio
import gc
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from appinfra.runtime import Chan, ChanClosedError, ChanReply, Promise
from appinfra.runtime.chan import chan as chan_module
from appinfra.runtime.chan import promise as promise_module
from appinfra.runtime.chan.endpoint import Endpoint
from appinfra.runtime.chan.link import Call, Result, link
from appinfra.runtime.chan.proxy import _ChanProxy
from appinfra.runtime.chan.relay import Relays
from appinfra.runtime.chan.waiter import ThreadWaiter
from tests.helpers.rt_io import NO_CONTROLS, running_io
from tests.helpers.wait import wait_until

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 5.0


@dataclass
class Path:
    """The two links from a Chan's *home* to its *user*, by way of the process
    holding the *far* and the *near* end."""

    home: Endpoint
    far: Endpoint
    near: Endpoint
    user: Endpoint

    def proxy(self, chan: Chan[Any]) -> _ChanProxy[Any]:
        """*chan*, homed at the home, as the user has it."""
        bounded = chan._bounded()
        between = self.far.proxy(self.home.home.register(chan), bounded)
        return self.user.proxy(self.near.home.register(between), bounded)


@pytest.fixture
def path() -> Iterator[Path]:
    with running_io() as io:

        def linked() -> tuple[Endpoint, Endpoint]:
            ends = link()
            a, b = (Endpoint(MagicMock(), io, end, NO_CONTROLS) for end in ends)
            return a, b

        path = Path(*linked(), *linked())
        yield path
        for endpoint in (path.user, path.near, path.far, path.home):
            endpoint.close()


def _fails() -> None:
    raise ImportError("no such class here")


class Undecodable:
    """Pickles, and fails to unpickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_fails, ())


def _lock() -> Any:
    return threading.Lock()


class PicklesOnce:
    """Pickles, and unpickles as what does not pickle."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_lock, ())


class TestCalls:
    def test_values_go_both_ways(self, path: Path) -> None:
        chan: Chan[Any] = Chan(2)
        proxy = path.proxy(chan)
        proxy.send({"x": [1]}, timeout=DUE)
        assert chan.recv(0) == {"x": [1]}
        chan.send(2)
        assert proxy.recv(timeout=DUE) == 2

    def test_a_coroutine_uses_it(self, path: Path) -> None:
        chan: Chan[int] = Chan(1)
        proxy = path.proxy(chan)

        async def through() -> int:
            await proxy.asend(3, timeout=DUE)
            return await proxy.arecv(timeout=DUE)

        assert asyncio.run(through()) == 3

    def test_a_timeout_takes_and_stores_nothing(self, path: Path) -> None:
        chan: Chan[int] = Chan(1)
        proxy = path.proxy(chan)
        with pytest.raises(TimeoutError):
            proxy.recv(timeout=0)
        chan.send(1)
        with pytest.raises(TimeoutError):
            proxy.send(2, timeout=0)
        assert (chan.recv(0), len(chan)) == (1, 0)

    def test_its_length_and_its_close_are_the_homes(self, path: Path) -> None:
        chan: Chan[int] = Chan(None)
        proxy = path.proxy(chan)
        chan.send(1)
        assert len(proxy) == 1
        proxy.close()
        assert proxy.recv(timeout=DUE) == 1
        with pytest.raises(ChanClosedError):
            proxy.recv(timeout=DUE)
        with pytest.raises(ChanClosedError):
            chan.send(2)

    def test_a_value_undecodable_between_fails_at_its_caller(self, path: Path) -> None:
        """The call alone: the next one runs, and nothing stays in flight."""
        chan: Chan[Any] = Chan(None)
        proxy = path.proxy(chan)
        with pytest.raises(ImportError):
            proxy.send(Undecodable(), timeout=DUE)
        chan.send(Undecodable())
        with pytest.raises(ImportError):
            proxy.recv(timeout=DUE)
        chan.send(1)
        assert proxy.recv(timeout=DUE) == 1
        assert wait_until(lambda: chan._state.inflight == 0)  # Private

    def test_a_chan_in_a_value_is_relayed_too(self, path: Path) -> None:
        outer: Chan[Chan[int]] = Chan(1)
        proxy = path.proxy(outer)
        mine: Chan[int] = Chan(1)
        proxy.send(mine, timeout=DUE)  # made at the user
        outer.recv(0).send(8, timeout=DUE)
        assert mine.recv(DUE) == 8

    def test_back_at_its_home_it_is_the_chan_itself(self, path: Path) -> None:
        outer: Chan[Chan[int]] = Chan(1)
        outside, inside = path.proxy(outer), Chan[int](1)
        outside.send(path.proxy(inside), timeout=DUE)
        assert outer.recv(0) is inside

    def test_released_by_its_user_its_home_lets_go_of_it(self, path: Path) -> None:
        proxy = path.proxy(Chan(1))
        proxy.send(1, timeout=DUE)
        assert len(path.home.home._objects) == 1  # Private: held for the user
        del proxy

        def released() -> bool:
            gc.collect()
            return not path.home.home._objects

        assert wait_until(released)


class TestPost:
    @pytest.mark.parametrize("capacity", [None, 0, 2])
    def test_a_proxy_handed_on_is_bounded_as_its_chan(
        self, path: Path, capacity: int | None
    ) -> None:
        """Through the codecs, as a value sent on: the process between holds
        a proxy, which crosses to the user as a Chan homed there."""
        chan: Chan[int] = Chan(capacity)
        between = path.far.decode(path.home.encode(chan))
        user = path.user.decode(path.near.encode(between))
        assert user._bounded() is chan._bounded()  # Private

    def test_a_post_reaches_the_home_through_the_process_between(
        self, path: Path
    ) -> None:
        chan: Chan[int] = Chan(None)
        proxy = path.user.decode(
            path.near.encode(path.far.decode(path.home.encode(chan)))
        )

        async def posts() -> None:
            proxy.post(1)

        asyncio.run(posts())
        assert chan.recv(timeout=DUE) == 1

    def test_posts_and_a_close_through_the_process_between_arrive_in_order(
        self, path: Path
    ) -> None:
        """The close posted last does not overtake the values posted before it."""
        chan: Chan[int] = Chan(None)
        proxy = path.proxy(chan)
        for i in range(500):
            proxy.post(i)
        proxy.close()
        assert [chan.recv(timeout=DUE) for _ in range(500)] == list(range(500))
        with pytest.raises(ChanClosedError):
            chan.recv(timeout=DUE)


class TestEnds:
    def test_a_receive_cancelled_takes_nothing(self, path: Path) -> None:
        chan: Chan[int] = Chan(None)
        proxy = path.proxy(chan)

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

    def test_a_value_its_receiver_left_behind_goes_back(self, path: Path) -> None:
        chan: Chan[int] = Chan(None)
        proxy = path.proxy(chan)
        chan.send(1)
        chan.send(2)
        waiter = ThreadWaiter()
        # Private: a receive answered as its caller leaves
        pending = path.user._start(proxy._object_id, "recv", (), None, waiter)
        assert waiter.wait(DUE)
        path.user.abandon(pending)
        assert wait_until(lambda: len(chan) == 2)
        assert [chan.recv(0), chan.recv(0)] == [1, 2]

    def test_the_users_end_leaves_the_values_to_others(self, path: Path) -> None:
        chan: Chan[int] = Chan(None)
        proxy = path.proxy(chan)
        path.user._start(proxy._object_id, "recv", (), None, ThreadWaiter())
        assert wait_until(lambda: len(chan._state.receivers) == 1)  # Private
        path.user.close()
        assert wait_until(lambda: not chan._state.receivers)
        chan.send(7)
        assert chan.recv(0) == 7

    def test_the_users_end_loses_a_value_on_its_way_to_it(self, path: Path) -> None:
        """Closed then, the Chan is drained: its receivers do not wait on."""
        chan: Chan[int] = Chan(None)
        proxy = path.proxy(chan)
        chan.send(1)
        waiter = ThreadWaiter()
        path.user._start(proxy._object_id, "recv", (), None, waiter)
        assert waiter.wait(DUE)  # answered, and neither taken nor given back
        chan.close()
        path.user.close()
        with pytest.raises(ChanClosedError):
            chan.recv(DUE)

    def test_the_homes_end_closes_it_for_its_user(self, path: Path) -> None:
        chan: Chan[int] = Chan(None)
        proxy = path.proxy(chan)
        errors: list[BaseException] = []

        def receives() -> None:
            try:
                proxy.recv()
            except ChanClosedError as e:
                errors.append(e)

        receiving = threading.Thread(target=receives)
        receiving.start()
        assert wait_until(lambda: len(chan._state.receivers) == 1)  # Private
        path.home.close()
        receiving.join(DUE)
        assert len(errors) == 1
        with pytest.raises(ChanClosedError):
            proxy.send(1, timeout=DUE)


@pytest.mark.parametrize(
    "bad, why",
    [(Undecodable, "no such class"), (PicklesOnce, "cannot pickle")],
    ids=["undecodable", "pickles-once"],
)
class TestAnswersLostBetween:
    def test_a_reply_is_answered_with_why(
        self, path: Path, bad: type[Any], why: str
    ) -> None:
        reply: ChanReply[Any] = ChanReply()
        copy = chan_module._rebuilt(path.proxy(reply._chan))  # Private: as it crosses
        copy.answer(bad())
        with pytest.raises(RuntimeError, match=f"could not be sent.*{why}"):
            reply.wait(DUE)

    def test_a_promise_is_settled_with_why(
        self, path: Path, bad: type[Any], why: str
    ) -> None:
        promise: Promise[Any] = Promise()
        copy = promise_module._rebuilt(path.proxy(promise._chan))
        copy.settle(bad())
        with pytest.raises(RuntimeError, match=f"could not be settled.*{why}"):
            promise.wait(DUE)

    def test_the_process_between_logs_it(
        self, path: Path, bad: type[Any], why: str
    ) -> None:
        path.proxy(Chan(1))._offer(bad())  # Private: a send no one waits for
        logged = path.near._lg.error
        assert wait_until(lambda: logged.called)
        assert why in str(logged.call_args.kwargs["extra"]["exception"])


class TestAnswers:
    def test_an_answer_that_comes_at_once_is_relayed(self, path: Path) -> None:
        """Answered on the far link's rt-io, another runtime's, before the
        relay has returned from making the call."""
        results: list[Result] = []
        relays = Relays(results.append)

        def answers(call: Call) -> bool:
            value = path.far._codec.encode(7)
            path.far._settle(Result(call.call_id, value=value, seq=1))
            return True

        # Private: where a relay's thread writes the Call it makes
        with patch.object(path.far, "_write", side_effect=answers):
            relays.start(Call(1, 1, "recv", b"", None), path.far, 1, ())
        assert results == [Result(1, value=7, seq=1)]
