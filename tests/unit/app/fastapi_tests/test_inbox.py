# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Inbox over a requests Chan in this process: each request is put on it as
the subprocess's IPCChannel puts one, with its reply Chan."""

from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.app.fastapi.runtime.inbox import Inbox, KeyOf, Serial
from appinfra.app.fastapi.runtime.ipc import Failure, Slot
from appinfra.runtime import Chan
from appinfra.runtime.chan import ClosedError


def _inbox(key: KeyOf | None = None) -> tuple[Inbox, Chan[Any]]:
    requests: Chan[Any] = Chan(None)
    return Inbox(MagicMock(), requests, key or Serial()), requests


def _request(requests: Chan[Any], data: Any, capacity: int | None = 64) -> Chan[Any]:
    """Put *data* on *requests* as a route does; its reply Chan."""
    reply: Chan[Any] = Chan(capacity)
    requests.send((data, reply))
    return reply


def _taken(inbox: Inbox, requests: Chan[Any], capacity: int | None = 64) -> Any:
    """A request put and taken: its key and its reply Chan."""
    reply = _request(requests, "x", capacity)
    key, _ = inbox.recv(timeout=0)
    return key, reply


def _held(reply: Chan[Any]) -> list[Any]:
    """The values *reply* holds now, taken from it."""
    values = []
    while len(reply):
        values.append(reply.recv(timeout=0))
    return values


def _closed(reply: Chan[Any]) -> bool:
    """Whether *reply*, read empty, is closed."""
    try:
        reply.recv(timeout=0)
    except ClosedError:
        return True
    except TimeoutError:
        return False
    raise AssertionError("a value was left")


class TestRecv:
    def test_each_request_comes_under_a_new_key(self) -> None:
        inbox, requests = _inbox()
        for data in "abc":
            _request(requests, data)
        taken = [inbox.recv(timeout=0) for _ in range(3)]
        assert [data for _, data in taken] == ["a", "b", "c"]
        assert [key for key, _ in taken] == [1, 2, 3]

    def test_a_late_reply_never_lands_on_a_later_request(self) -> None:
        inbox, requests = _inbox()
        first, _ = _taken(inbox, requests)
        inbox.reply(first, "done")
        second, reply = _taken(inbox, requests)
        assert second != first
        assert not inbox.reply(first, "late")
        assert _held(reply) == []

    def test_no_request_in_time_raises(self) -> None:
        inbox, _ = _inbox()
        with pytest.raises(TimeoutError):
            inbox.recv(timeout=0)

    def test_iteration_ends_once_it_is_closed(self) -> None:
        inbox, requests = _inbox()
        _request(requests, "a")
        inbox.close()
        assert [data for _, data in inbox] == ["a"]
        with pytest.raises(ClosedError):
            inbox.recv(timeout=0)


class TestKey:
    def test_a_request_comes_under_the_key_it_carries(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        reply = _request(requests, {"id": "r-7"})
        key, request = inbox.recv(timeout=0)
        assert key == "r-7"
        assert inbox.reply("r-7", "done")
        assert _held(reply) == ["done"]

    def test_a_key_in_use_refuses_the_later_request(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        first = _request(requests, {"id": "r-1"})
        inbox.recv(timeout=0)
        second = _request(requests, {"id": "r-1"})
        with pytest.raises(TimeoutError):  # refused, not handed out
            inbox.recv(timeout=0)
        (failure,) = _held(second)
        assert isinstance(failure, Failure)
        assert "reply key in use" in str(failure.error)
        assert _closed(second)
        assert inbox.reply("r-1", "still the first's", final=False)
        assert _held(first) == ["still the first's"]

    def test_a_request_without_a_key_is_refused_and_the_next_taken(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        bad = _request(requests, {})
        _request(requests, {"id": "r-2"})
        assert inbox.recv(timeout=0)[0] == "r-2"
        (failure,) = _held(bad)
        assert "no reply key" in str(failure.error)
        assert inbox.pending == 1


class TestReply:
    def test_replies_arrive_in_order_and_final_ends_the_request(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests)
        assert inbox.reply(key, 1, final=False)
        assert inbox.reply(key, 2, final=False)
        assert inbox.reply(key, 3)
        assert _held(reply) == [1, 2, 3]
        assert _closed(reply)
        assert inbox.pending == 0

    def test_an_unknown_key_is_refused(self) -> None:
        inbox, _ = _inbox()
        assert not inbox.reply(99, "x")

    def test_a_reply_its_route_closed_is_refused_and_forgotten(self) -> None:
        """The client went: the producer learns it from reply()."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests)
        assert inbox.pending == 1
        reply.close()  # as the route does once it stops waiting
        assert not inbox.reply(key, "chunk")
        assert inbox.pending == 0

    def test_fail_ends_the_request_with_the_error(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests)
        error = ValueError("no such model")
        assert inbox.fail(key, error)
        assert _held(reply) == [Failure(error)]
        assert _closed(reply)
        assert not inbox.fail(key, error)


class TestSubmitted:
    """Requests of a route's submit(): one reply each, posted to the Chan
    all of a run's submit() calls share."""

    def _taken(self, inbox: Inbox, requests: Chan[Any], replies: Chan[Any]) -> Any:
        requests.send(("x", Slot(replies, 7)))
        key, _ = inbox.recv(timeout=0)
        return key

    def test_the_reply_goes_out_by_number_and_ends_the_request(self) -> None:
        inbox, requests = _inbox()
        replies: Chan[Any] = Chan(None)
        key = self._taken(inbox, requests, replies)
        assert inbox.pending == 1
        assert inbox.reply(key, "done", final=False)  # one reply, whatever final
        assert _held(replies) == [(7, "done")]
        assert inbox.pending == 0
        assert not inbox.reply(key, "more")

    def test_fail_posts_the_failure(self) -> None:
        inbox, requests = _inbox()
        replies: Chan[Any] = Chan(None)
        key = self._taken(inbox, requests, replies)
        error = ValueError("no such model")
        assert inbox.fail(key, error)
        assert _held(replies) == [(7, Failure(error))]

    def test_a_reply_after_the_run_ended_is_refused_and_forgotten(self) -> None:
        inbox, requests = _inbox()
        replies: Chan[Any] = Chan(None)
        key = self._taken(inbox, requests, replies)
        replies.close()  # as a proxy's link that ended
        assert not inbox.reply(key, "late")
        assert inbox.pending == 0

    def test_a_reply_that_does_not_pickle_leaves_the_request_open(self) -> None:
        inbox, requests = _inbox()
        unsendable = _Unsendable()
        requests.send(("x", Slot(unsendable, 7)))
        key, _ = inbox.recv(timeout=0)
        with pytest.raises(TypeError):
            inbox.reply(key, "x")
        assert inbox.pending == 1

    def test_a_refused_request_gets_its_failure(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        replies: Chan[Any] = Chan(None)
        requests.send(({}, Slot(replies, 3)))
        with pytest.raises(TimeoutError):
            inbox.recv(timeout=0)
        ((number, failure),) = _held(replies)
        assert number == 3
        assert "no reply key" in str(failure.error)

    def test_a_key_in_use_by_a_stream_refuses_a_submit(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        _request(requests, {"id": "r-1"})
        inbox.recv(timeout=0)
        replies: Chan[Any] = Chan(None)
        requests.send(({"id": "r-1"}, Slot(replies, 1)))
        with pytest.raises(TimeoutError):
            inbox.recv(timeout=0)
        ((_, failure),) = _held(replies)
        assert "reply key in use" in str(failure.error)


class TestSlowClient:
    """A reply Chan that is full: its replies are kept, and sent in order."""

    def test_replies_past_the_capacity_are_kept_until_there_is_room(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=2)
        for i in range(5):
            assert inbox.reply(key, i, final=False)  # never waits or refuses
        assert _held(reply) == [0, 1]
        assert inbox.flush()  # room for two more: 4 is still kept
        assert _held(reply) == [2, 3]
        assert not inbox.flush()
        assert _held(reply) == [4]

    def test_a_reply_behind_kept_ones_is_not_sent_ahead_of_them(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)  # kept
        assert _held(reply) == ["a"]
        inbox.reply(key, "c", final=False)  # there is room, and "b" goes first
        assert _held(reply) == []
        inbox.flush()
        assert _held(reply) == ["b"]

    def test_recv_sends_what_is_kept(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)
        assert _held(reply) == ["a"]
        with pytest.raises(TimeoutError):
            inbox.recv(timeout=0)
        assert _held(reply) == ["b"]

    def test_a_kept_final_ends_the_request_once_it_is_sent(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        assert inbox.reply(key, "last")  # kept
        assert not inbox.reply(key, "more")  # ended, though not sent yet
        assert inbox.pending == 1
        assert _held(reply) == ["a"]
        assert not inbox.flush()
        assert _held(reply) == ["last"]
        assert _closed(reply)
        assert inbox.pending == 0

    def test_a_slow_client_that_goes_drops_what_was_kept(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)
        reply.close()
        assert not inbox.flush()
        assert inbox.pending == 0
        assert not inbox.reply(key, "c", final=False)

    def test_a_kept_value_that_does_not_pickle_ends_the_request(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)
        inbox._replies[key] = unsendable = _Unsendable()  # Private
        assert not inbox.flush()
        assert inbox.pending == 0
        assert _closed(unsendable)
        assert inbox._lg.warning.called  # Private
        assert _held(reply) == ["a"]


class _Unsendable(Chan[Any]):
    """A reply whose send() fails as a proxy's does for a value that does not
    pickle."""

    __slots__ = ()

    def __init__(self) -> None:
        super().__init__(None)

    def send(self, value: Any, timeout: float | None = None, **_: Any) -> None:
        raise TypeError("cannot pickle '_thread.lock' object")
