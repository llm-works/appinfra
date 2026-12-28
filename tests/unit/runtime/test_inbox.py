# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Inbox and InboxClient, both on one event loop."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Hashable
from operator import itemgetter
from types import SimpleNamespace
from typing import Any

import pytest

import appinfra.runtime.chan.deadline as deadline_module
from appinfra.runtime import (
    BacklogError,
    ChanClosedError,
    Inbox,
    InboxClient,
    InboxConfig,
    StoppedError,
    StopSignal,
)
from tests.helpers.loop_clock import hold_clock, settled

pytestmark = pytest.mark.asyncio

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0
# A value over any max_unread of SMALL's
BIG = b"x" * 10_000
SMALL = InboxConfig(max_unread=5_000)


class Stream:
    """A stream under way: its key at the inbox, and its values so far unread."""

    def __init__(self, inbox: Inbox, body: Any) -> None:
        self._inbox, self._body = inbox, body
        self.values = inbox.client().astream(body, DUE)

    async def __aenter__(self) -> Stream:
        """Its request taken, and the first value sent and read."""
        first = asyncio.ensure_future(anext(self.values))
        self.key, body = await self._inbox.arecv(DUE)
        assert body == self._body
        assert self._inbox.reply(self.key, "first", final=False)
        assert await first == "first"
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.values.aclose()


async def _rest(values: AsyncIterator[Any]) -> list[Any]:
    return [value async for value in values]


async def _taken(inbox: Inbox, client: InboxClient, body: Any) -> tuple[Any, Any]:
    """A submit() of *body* under way, and its key."""
    submit = asyncio.ensure_future(client.asubmit(body, DUE))
    key, _ = await inbox.arecv(DUE)
    return submit, key


# -- answers ------------------------------------------------------------------


async def test_answers_go_to_their_requests_in_any_order() -> None:
    inbox = Inbox(InboxConfig())
    a, key_a = await _taken(inbox, inbox.client(), "a")
    b, key_b = await _taken(inbox, inbox.client(), "b")
    assert inbox.pending_count == 2
    assert inbox.reply(key_b, "for b") and inbox.reply(key_a, "for a")
    assert (await a, await b) == ("for a", "for b")
    assert inbox.pending_count == 0
    assert not inbox.reply(key_a, "again")


async def test_a_stream_yields_its_values_up_to_the_last() -> None:
    inbox = Inbox(InboxConfig())
    async with Stream(inbox, "s") as stream:
        for value in (1, 2):
            assert inbox.reply(stream.key, value, final=False)
        assert inbox.reply(stream.key, 3)
        assert not inbox.reply(stream.key, 4)
        assert await _rest(stream.values) == [1, 2, 3]


async def test_a_failure_is_raised_after_what_was_sent() -> None:
    inbox = Inbox(InboxConfig())
    async with Stream(inbox, "s") as stream:
        inbox.reply(stream.key, 1, final=False)
        assert inbox.fail(stream.key, LookupError("no such model"))
        assert not inbox.fail(stream.key, LookupError("again"))
        assert await anext(stream.values) == 1
        with pytest.raises(LookupError, match="no such model"):
            await anext(stream.values)


class OddError(Exception):
    """One that pickles, and whose copy cannot be made."""

    def __init__(self, a: int, b: int) -> None:
        super().__init__(f"{a} and {b}")


async def test_a_failure_that_would_not_arrive_is_named() -> None:
    inbox = Inbox(InboxConfig())
    submit, key = await _taken(inbox, inbox.client(), "a")
    assert inbox.fail(key, OddError(1, 2))
    with pytest.raises(RuntimeError, match="OddError: 1 and 2"):
        await submit


async def test_a_value_that_does_not_pickle_leaves_the_request_pending() -> None:
    inbox = Inbox(InboxConfig())
    submit, key = await _taken(inbox, inbox.client(), "a")
    with pytest.raises(TypeError, match="pickle"):
        inbox.reply(key, threading.Lock())
    assert inbox.reply(key, "fine")
    assert await submit == "fine"


def _broken() -> None:
    raise ValueError("bad state")


class Unloadable:
    """One that pickles, and whose copy cannot be made."""

    def __reduce__(self) -> tuple[Callable[[], None], tuple[()]]:
        return _broken, ()


async def test_a_value_that_does_not_load_says_so_at_its_caller() -> None:
    inbox = Inbox(InboxConfig())
    submit, key = await _taken(inbox, inbox.client(), "a")
    assert inbox.reply(key, Unloadable())
    with pytest.raises(RuntimeError, match="not be read: ValueError: bad state"):
        await submit


# -- keys ---------------------------------------------------------------------


async def test_a_pending_key_is_refused_to_a_second_request() -> None:
    inbox = Inbox(InboxConfig(), key=itemgetter("id"))
    client = inbox.client()
    first, key = await _taken(inbox, client, {"id": 7})
    assert key == 7
    second = asyncio.ensure_future(client.asubmit({"id": 7}, DUE))
    third, _ = await _taken(inbox, client, {"id": 8})  # the second is not given
    with pytest.raises(ValueError, match="another request of key 7 is pending"):
        await second
    assert inbox.reply(7, "one") and inbox.reply(8, "three")
    assert (await first, await third) == ("one", "three")


@pytest.mark.parametrize(
    ("body", "why"), [({}, "KeyError: 'id'"), ({"id": []}, "TypeError: .*unhashable")]
)
async def test_a_request_without_a_key_fails_alone(body: Any, why: str) -> None:
    inbox = Inbox(InboxConfig(), key=itemgetter("id"))
    client = inbox.client()
    refused = asyncio.ensure_future(client.asubmit(body, DUE))
    fine, key = await _taken(inbox, client, {"id": 1})
    with pytest.raises(ValueError, match=f"no key for the request: {why}"):
        await refused
    assert inbox.reply(key, "fine") and await fine == "fine"


async def test_a_key_function_that_counts_as_false_is_used() -> None:
    class ById(dict[int, Any]):
        """Empty, so false."""

        def __call__(self, body: Any) -> Any:
            return body["id"]

    inbox = Inbox(InboxConfig(), key=ById())
    asked, key = await _taken(inbox, inbox.client(), {"id": 7})
    assert key == 7
    assert inbox.reply(7, "fine") and await asked == "fine"


async def test_a_key_used_again_outlives_its_earlier_callers_leaving() -> None:
    """The earlier request ended, its caller yet to read the last value: that
    one's leaving does not end the request that has the key now."""
    inbox = Inbox(InboxConfig(), key=lambda body: "same")
    async with Stream(inbox, "earlier") as earlier:
        assert inbox.reply("same", "last")
        later, _ = await _taken(inbox, inbox.client(), "later")
        assert await _rest(earlier.values) == ["last"]
    assert inbox.pending_count == 1
    assert inbox.reply("same", "for the later")
    assert await later == "for the later"


# -- a caller that leaves -----------------------------------------------------


async def test_a_caller_that_leaves_ends_its_request() -> None:
    inbox = Inbox(InboxConfig())
    async with Stream(inbox, "s") as stream:
        gone = inbox.gone(stream.key)
        assert not gone.is_set()
    assert gone.is_set() and inbox.gone(stream.key).is_set()
    assert not inbox.reply(stream.key, "late")
    assert inbox.pending_count == 0


async def test_a_request_whose_caller_left_is_not_given() -> None:
    inbox = Inbox(InboxConfig())
    with pytest.raises(TimeoutError):
        await inbox.client().asubmit("left", timeout=0)
    submit, key = await _taken(inbox, inbox.client(), "stays")
    assert inbox.pending_count == 1
    assert inbox.reply(key, "yes") and await submit == "yes"


# -- the limit on what is unread ----------------------------------------------


async def test_a_stream_over_the_limit_ends_after_what_was_sent() -> None:
    inbox = Inbox(SMALL)
    async with Stream(inbox, "s") as stream:
        gone = inbox.gone(stream.key)
        assert inbox.reply(stream.key, BIG, final=False)
        assert not inbox.reply(stream.key, "too much", final=False)
        assert gone.is_set() and inbox.pending_count == 0
        assert await anext(stream.values) == BIG
        with pytest.raises(BacklogError, match="5000 bytes of it unread"):
            await anext(stream.values)


async def test_one_answer_or_the_last_value_may_be_of_any_size() -> None:
    inbox = Inbox(SMALL)
    submit, key = await _taken(inbox, inbox.client(), "one")
    assert inbox.reply(key, BIG)
    assert await submit == BIG
    async with Stream(inbox, "s") as stream:
        assert inbox.reply(stream.key, BIG, final=False)
        assert inbox.reply(stream.key, BIG)
        assert await _rest(stream.values) == [BIG, BIG]


async def test_no_limit_takes_any_backlog() -> None:
    inbox = Inbox(InboxConfig(max_unread=None))
    async with Stream(inbox, "s") as stream:
        for _ in range(100):
            assert inbox.reply(stream.key, BIG, final=False)
        inbox.reply(stream.key, "last")
        assert len(await _rest(stream.values)) == 101


async def _waiting(inbox: Inbox, key: Hashable, **given: Any) -> asyncio.Task[bool]:
    """An areply() for *key* that waits for room."""
    assert inbox.reply(key, BIG, final=False)
    reply = asyncio.ensure_future(inbox.areply(key, "next", final=False, **given))
    await asyncio.sleep(0)  # to its wait
    assert not reply.done()
    return reply


async def test_a_reply_that_waits_goes_once_the_caller_has_read() -> None:
    inbox = Inbox(SMALL)
    async with Stream(inbox, "s") as stream:
        reply = await _waiting(inbox, stream.key, timeout=DUE)
        assert await anext(stream.values) == BIG
        assert await reply
        assert await anext(stream.values) == "next"


async def test_a_reply_that_waits_returns_as_the_caller_leaves() -> None:
    inbox = Inbox(SMALL)
    async with Stream(inbox, "s") as stream:
        reply = await _waiting(inbox, stream.key, timeout=DUE)
    assert not await reply


@pytest.mark.parametrize(
    "end",
    [
        lambda inbox, key: inbox.fail(key, ValueError("cancelled")),
        lambda inbox, key: inbox.reply(key, "last"),
        lambda inbox, key: not inbox.reply(key, "no room", final=False),
    ],
    ids=["fail", "last", "cut-off"],
)
async def test_a_reply_that_waits_returns_as_another_ends_the_request(
    end: Callable[[Inbox, Hashable], bool],
) -> None:
    inbox = Inbox(SMALL)
    async with Stream(inbox, "s") as stream:
        reply = await _waiting(inbox, stream.key, timeout=None)
        assert end(inbox, stream.key)
        assert not await asyncio.wait_for(reply, DUE)


async def test_a_stop_ends_the_wait_and_not_the_request() -> None:
    inbox, stop = Inbox(SMALL), StopSignal()
    async with Stream(inbox, "s") as stream:
        reply = await _waiting(inbox, stream.key, timeout=DUE, stop=stop)
        stop.set()
        with pytest.raises(StoppedError):
            await reply
        assert inbox.reply(stream.key, "last")
        assert await _rest(stream.values) == [BIG, "last"]


async def test_a_wait_without_room_in_time_ends_the_request() -> None:
    inbox = Inbox(SMALL)
    async with Stream(inbox, "s") as stream:
        reply = await _waiting(inbox, stream.key, timeout=0.01)
        with pytest.raises(TimeoutError, match="5000 bytes of it unread"):
            await reply
        assert inbox.pending_count == 0
        assert await anext(stream.values) == BIG
        with pytest.raises(BacklogError):
            await anext(stream.values)


# -- a stream's timeout -------------------------------------------------------


@pytest.fixture
def pass_time(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Moves the deadlines' clock, which stands still otherwise."""
    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(deadline_module, "time", clock)
    return lambda seconds: now.append(now.pop() + seconds)


async def _full(inbox: Inbox) -> None:
    """Fill the queue of *inbox*, its max_pending 1: the next request waits."""
    with pytest.raises(TimeoutError):
        await inbox.client().asubmit("left", timeout=0)


async def test_a_wait_to_be_sent_is_part_of_the_first_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox, advance = Inbox(InboxConfig(max_pending=1)), hold_clock(monkeypatch)
    await _full(inbox)
    value = asyncio.ensure_future(anext(inbox.client().astream("waits", DUE)))
    await asyncio.sleep(0)  # to its wait
    advance(DUE / 2)
    assert (await inbox.arecv(DUE))[1] == "waits"  # sent once there was room
    advance(DUE / 2)
    with pytest.raises(TimeoutError):
        await settled(value)


async def test_each_later_value_has_the_whole_timeout(pass_time) -> None:
    inbox = Inbox(InboxConfig())
    async with Stream(inbox, "s") as stream:
        pass_time(DUE)
        value = asyncio.ensure_future(anext(stream.values))
        await asyncio.sleep(0)  # to its wait
        assert inbox.reply(stream.key, "last")
        assert await value == "last"


# -- a request that waits to be sent ------------------------------------------


async def test_one_whose_caller_leaves_is_taken_back() -> None:
    inbox = Inbox(InboxConfig(max_pending=1))
    await _full(inbox)
    client = inbox.client()
    waits = asyncio.ensure_future(client.asubmit("waits", DUE))
    await asyncio.sleep(0)  # to its wait
    waits.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waits
    assert client.pending_count == 0
    submit, _ = await _taken(inbox, client, "next")  # not "waits"
    submit.cancel()


async def test_one_is_refused_as_the_inbox_closes() -> None:
    inbox = Inbox(InboxConfig(max_pending=1))
    await _full(inbox)
    client = inbox.client()
    waits = asyncio.ensure_future(client.asubmit("waits", DUE))
    await asyncio.sleep(0)  # to its wait
    inbox.close()
    with pytest.raises(ChanClosedError):
        await waits
    assert client.pending_count == 0


# -- the client, and the end --------------------------------------------------


async def test_a_blocking_request_on_a_loop_is_refused_unsent() -> None:
    inbox = Inbox(InboxConfig())
    client = inbox.client()
    with pytest.raises(RuntimeError, match="await asubmit"):
        client.submit("a", DUE)
    with pytest.raises(RuntimeError, match="await astream"):
        next(client.stream("a", DUE))
    assert client.pending_count == 0 and len(inbox._requests) == 0


async def test_requests_over_max_pending_are_refused() -> None:
    inbox = Inbox(InboxConfig(max_pending=1))
    client = inbox.client()
    submit, key = await _taken(inbox, client, "a")
    assert client.pending_count == 1
    with pytest.raises(RuntimeError, match=r"max pending requests exceeded \(1\)"):
        await client.asubmit("b", DUE)
    inbox.reply(key, "done")
    assert await submit == "done"
    assert client.pending_count == 0


async def test_a_closed_inbox_gives_what_was_sent_and_takes_no_more() -> None:
    inbox = Inbox(InboxConfig())
    submit = asyncio.ensure_future(inbox.client().asubmit("before", DUE))
    await asyncio.sleep(0)  # to its wait
    inbox.close()
    with pytest.raises(ChanClosedError):
        await inbox.client().asubmit("after", DUE)
    async for key, body in inbox:
        assert body == "before" and inbox.reply(key, "taken")
    assert await submit == "taken"


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        ({"max_unread": 0}, "max_unread must be a positive int, not 0"),
        ({"max_unread": "16MB"}, "max_unread must be a positive int, not '16MB'"),
        ({"max_pending": True}, "max_pending must be a positive int, not True"),
        ({"response_timeout": 0}, "response_timeout must be positive, not 0"),
        ({"response_timeout": "1m"}, "response_timeout must be a number, not '1m'"),
    ],
)
async def test_an_invalid_config_is_refused(fields: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        InboxConfig(**fields)
