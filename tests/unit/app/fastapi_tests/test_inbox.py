# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Inbox over a requests Chan in this process: each request is put on it as
the subprocess's IPCChannel puts one, with its reply Chan."""

import itertools
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.app.fastapi.runtime import inbox as inbox_module
from appinfra.app.fastapi.runtime.inbox import Inbox, KeyOf, Serial
from appinfra.app.fastapi.runtime.ipc import Failure, Final, GaveUp, Request, Run
from appinfra.runtime import Chan, ChanReply
from appinfra.runtime.chan import ClosedError

RUN = (1, 1)  # a subprocess run: the server's start, the run's task id
NEXT = (1, 2)  # the run a restart starts after it
_IDS = itertools.count(1)


def _inbox(key: KeyOf | None = None) -> tuple[Inbox, Chan[Any]]:
    requests: Chan[Any] = Chan(None)
    return Inbox(MagicMock(), requests, key or Serial()), requests


def _send(requests: Chan[Any], data: Any, reply: Any, run: Run = RUN) -> int:
    """Put *data* on *requests* as a route does; its id."""
    ident = next(_IDS)
    requests.send(Request(data, reply, run, ident))
    return ident


def _request(requests: Chan[Any], data: Any, capacity: int | None = 64) -> Chan[Any]:
    """Put *data* on *requests* as a route's stream() does; its reply Chan."""
    reply: Chan[Any] = Chan(capacity)
    _send(requests, data, reply)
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

    def test_the_wait_is_what_is_left_after_the_flush(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A flush that takes the whole timeout leaves no wait after it."""
        now = [0.0]
        monkeypatch.setattr(inbox_module.time, "monotonic", lambda: now[0])
        requests = MagicMock()
        requests.recv.side_effect = TimeoutError
        inbox = Inbox(MagicMock(), requests, Serial())

        def flush() -> bool:
            now[0] = 2.0  # past the deadline
            return False

        monkeypatch.setattr(inbox, "flush", flush)
        with pytest.raises(TimeoutError):
            inbox.recv(timeout=1.0)
        assert requests.recv.call_args.args[0] == 0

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
        assert _held(reply) == [Final("done")]

    def test_a_request_without_a_key_is_refused_and_the_next_taken(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        bad = _request(requests, {})
        _request(requests, {"id": "r-2"})
        assert inbox.recv(timeout=0)[0] == "r-2"
        (failure,) = _held(bad)
        assert "no reply key" in str(failure.error)
        assert inbox.pending_count == 1

    def test_a_key_that_does_not_hash_refuses_that_request_alone(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        bad = _request(requests, {"id": ["r", 1]})
        _request(requests, {"id": "r-2"})
        assert inbox.recv(timeout=0)[0] == "r-2"
        (failure,) = _held(bad)
        assert "no reply key" in str(failure.error)


class TestReply:
    def test_replies_arrive_in_order_and_final_ends_the_request(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests)
        assert inbox.reply(key, 1, final=False)
        assert inbox.reply(key, 2, final=False)
        assert inbox.reply(key, 3)
        assert _held(reply) == [1, 2, Final(3)]
        assert _closed(reply)
        assert inbox.pending_count == 0

    def test_an_unknown_key_is_refused(self) -> None:
        inbox, _ = _inbox()
        assert not inbox.reply(99, "x")

    def test_a_reply_its_route_closed_is_refused_and_forgotten(self) -> None:
        """The client went: the producer learns it from reply()."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests)
        assert inbox.pending_count == 1
        reply.close()  # as the route does once it stops waiting
        assert not inbox.reply(key, "chunk")
        assert inbox.pending_count == 0

    def test_fail_ends_the_request_with_the_error(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests)
        error = ValueError("no such model")
        assert inbox.fail(key, error)
        assert _held(reply) == [Failure(error)]
        assert _closed(reply)
        assert not inbox.fail(key, error)

    def test_a_failure_that_does_not_pickle_ends_the_stream_without_it(self) -> None:
        inbox, requests = _inbox()
        key, _ = _taken(inbox, requests)
        inbox._streams[key] = unsendable = _Unsendable()  # Private
        assert inbox.fail(key, ValueError("no such model"))
        assert _closed(unsendable)  # no final value: the route raises
        assert inbox.pending_count == 0
        assert inbox._lg.warning.called  # Private


class TestSubmitted:
    """Requests of a route's submit(): one reply each, through a ChanReply."""

    def _taken(self, inbox: Inbox, requests: Chan[Any], data: Any = "x") -> Any:
        reply: ChanReply[Any] = ChanReply()
        ident = _send(requests, data, reply)
        key, _ = inbox.recv(timeout=0)
        return key, reply, ident

    def test_the_reply_answers_and_ends_the_request(self) -> None:
        inbox, requests = _inbox()
        key, reply, _ = self._taken(inbox, requests)
        assert inbox.pending_count == 1
        assert inbox.reply(key, "done", final=False)  # one reply, whatever final
        assert reply.wait(timeout=0) == "done"
        assert inbox.pending_count == 0
        assert not inbox.reply(key, "more")

    def test_fail_raises_the_error_in_the_route(self) -> None:
        inbox, requests = _inbox()
        key, reply, _ = self._taken(inbox, requests)
        assert inbox.fail(key, ValueError("no such model"))
        with pytest.raises(ValueError, match="no such model"):
            reply.wait(timeout=0)

    def test_a_give_up_ends_the_request(self) -> None:
        inbox, requests = _inbox()
        key, _, ident = self._taken(inbox, requests)
        requests.send(GaveUp(RUN, ident))  # as a submit() that timed out sends
        with pytest.raises(TimeoutError):  # takes the give-up
            inbox.recv(timeout=0)
        assert inbox.pending_count == 0
        assert not inbox.reply(key, "late")

    def test_a_give_up_of_another_run_is_ignored(self) -> None:
        """Ids are a run's own: another run's give-up, of the same id, is not
        this request's."""
        inbox, requests = _inbox()
        key, _, ident = self._taken(inbox, requests)
        requests.send(GaveUp(NEXT, ident))
        with pytest.raises(TimeoutError):
            inbox.recv(timeout=0)
        assert inbox.pending_count == 1

    def test_a_reply_crossing_its_give_up_is_taken_and_dropped(self) -> None:
        inbox, requests = _inbox()
        key, reply, _ = self._taken(inbox, requests)
        with pytest.raises(TimeoutError):
            reply.wait(timeout=0)  # as a submit() that timed out
        assert inbox.reply(key, "late")  # its give-up not taken yet
        assert inbox.pending_count == 0

    def test_a_refused_request_gets_its_failure(self) -> None:
        inbox, requests = _inbox(key=lambda request: request["id"])
        reply: ChanReply[Any] = ChanReply()
        _send(requests, {}, reply)
        with pytest.raises(TimeoutError):
            inbox.recv(timeout=0)
        with pytest.raises(ValueError, match="no reply key"):
            reply.wait(timeout=0)


class TestRuns:
    """A subprocess run that ends takes its requests with it, and only its."""

    def test_the_requests_of_a_run_that_ended_have_ended(self) -> None:
        inbox, requests = _inbox()
        stream, _ = _taken(inbox, requests)
        _send(requests, "x", ChanReply())
        call, _ = inbox.recv(timeout=0)
        inbox._end_run(RUN)  # Private: as the server does once the run ends
        assert inbox.pending_count == 0
        assert not inbox.reply(stream, "late", final=False)
        assert not inbox.reply(call, "late")

    def test_the_next_runs_requests_outlive_the_end_of_the_one_before(self) -> None:
        """A restart's first request can come before the server sees the run
        before it end."""
        inbox, requests = _inbox()
        old, _ = _taken(inbox, requests)
        _send(requests, "new", Chan(1), run=NEXT)
        new, _ = inbox.recv(timeout=0)
        inbox._end_run(RUN)  # Private
        assert not inbox.reply(old, "late", final=False)
        assert inbox.reply(new, "on time", final=False)
        assert inbox.pending_count == 1

    def test_the_end_of_a_run_ends_the_requests_of_the_runs_before_it(self) -> None:
        """Runs the server never saw: restarts that ended before it looked."""
        inbox, requests = _inbox()
        first, _ = _taken(inbox, requests)
        _send(requests, "next", Chan(1), run=NEXT)
        second, _ = inbox.recv(timeout=0)
        inbox._end_run((1, 3))  # Private
        assert inbox.pending_count == 0
        assert not inbox.reply(first, "late", final=False)
        assert not inbox.reply(second, "late", final=False)

    def test_a_request_of_a_run_that_ended_is_not_taken(self) -> None:
        inbox, requests = _inbox()
        _request(requests, "old")  # sent before its run ended, taken after
        _send(requests, "new", Chan(1), run=NEXT)
        inbox._end_run(RUN)  # Private
        assert inbox.recv(timeout=0)[1] == "new"
        assert inbox.pending_count == 1

    def test_a_late_end_of_an_earlier_run_takes_back_no_later_one(self) -> None:
        """An end seen after a later run's: the later run stays ended, and the
        one after it is taken."""
        inbox, requests = _inbox()
        inbox._end_run(NEXT)  # Private
        inbox._end_run(RUN)  # Private
        _send(requests, "late", Chan(1), run=NEXT)
        _send(requests, "after", Chan(1), run=(1, 3))
        assert inbox.recv(timeout=0)[1] == "after"
        assert inbox.pending_count == 1


class TestSlowClient:
    """A reply Chan that is full: its replies are kept, and sent in order."""

    def test_replies_past_the_capacity_are_kept_until_there_is_room(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=2)
        for i in range(5):
            assert inbox.reply(key, i, final=False)  # never waits or refuses
        assert inbox.kept(key) == 3
        assert _held(reply) == [0, 1]
        assert inbox.flush()  # room for two more: 4 is still kept
        assert _held(reply) == [2, 3]
        assert not inbox.flush()
        assert _held(reply) == [4]
        assert inbox.kept(key) == 0

    def test_the_first_value_kept_wakes_a_waiting_recv(self) -> None:
        """A recv() waiting with nothing kept has no timeout to send it on."""
        inbox, requests = _inbox()
        key, _ = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        assert len(requests) == 0
        inbox.reply(key, "b", final=False)  # kept: the first
        assert len(requests) == 1  # what wakes recv()
        inbox.reply(key, "c", final=False)  # kept behind it: recv() is awake
        assert len(requests) == 1
        with pytest.raises(TimeoutError):  # takes the wake, and no request
            inbox.recv(timeout=0)

    def test_one_wake_at_most_waits_on_the_requests(self) -> None:
        """A client a value behind keeps and empties the backlog on each
        reply: the wakes would fill the room requests and give-ups have."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, 0, final=False)
        for i in range(1, 10):
            inbox.reply(key, i, final=False)  # kept, the one before it sent
            reply.recv(timeout=0)  # the client takes one
        assert len(requests) == 1
        with pytest.raises(TimeoutError):  # takes it; the next keep wakes again
            inbox.recv(timeout=0)

    def test_a_value_that_does_not_load_is_refused_with_room_too(self) -> None:
        """Not only when it is kept: the answer does not hang on the room."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        with pytest.raises(TypeError):
            inbox.reply(key, _UnloadableError(1, 2), final=False)
        assert _held(reply) == []

    def test_a_kept_value_is_sent_as_it_was_replied(self) -> None:
        """Not as its producer changed it since, as a send then would not."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        chunk = ["b"]
        inbox.reply(key, chunk, final=False)  # kept
        chunk.append("changed")
        assert _held(reply) == ["a"]
        inbox.flush()
        assert _held(reply) == [["b"]]

    def test_a_reply_to_a_route_gone_with_values_kept_is_refused(self) -> None:
        """reply() tells the producer the client went, kept values or none."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)  # kept
        reply.close()  # as the route does once its client went
        assert not inbox.reply(key, "c", final=False)
        assert inbox.pending_count == 0

    def test_a_failure_to_a_route_gone_with_values_kept_is_refused(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)  # kept
        reply.close()
        assert not inbox.fail(key, ValueError("no such model"))

    def test_a_reply_behind_kept_ones_is_not_sent_ahead_of_them(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)  # kept
        assert _held(reply) == ["a"]
        inbox.reply(key, "c", final=False)  # there is room: "b" goes first
        assert _held(reply) == ["b"]
        assert inbox.kept(key) == 1
        inbox.flush()
        assert _held(reply) == ["c"]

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
        assert inbox.pending_count == 1
        assert _held(reply) == ["a"]
        assert not inbox.flush()
        assert _held(reply) == [Final("last")]
        assert _closed(reply)
        assert inbox.pending_count == 0

    def test_a_slow_client_that_goes_drops_what_was_kept(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)
        reply.close()
        assert not inbox.flush()
        assert inbox.pending_count == 0
        assert not inbox.reply(key, "c", final=False)

    def test_a_value_that_does_not_pickle_raises_though_it_would_be_kept(
        self,
    ) -> None:
        """As one with room does: the stream goes on."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        with pytest.raises(Exception, match="pickle"):
            inbox.reply(key, lambda: 0, final=False)
        assert inbox.reply(key, "b", final=False)
        assert inbox.kept(key) == 1

    def test_a_value_that_pickles_only_over_a_link_raises_though_there_is_room(
        self,
    ) -> None:
        """As it would once kept: a stream value pickles on its own, whatever
        the client's speed."""
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests)
        with pytest.raises(TypeError, match="only over a link"):
            inbox.reply(key, {"more": Chan(1)}, final=False)
        assert inbox.reply(key, "b")
        assert _held(reply) == [Final("b")]

    def test_a_kept_value_whose_send_fails_ends_the_request(self) -> None:
        inbox, requests = _inbox()
        key, reply = _taken(inbox, requests, capacity=1)
        inbox.reply(key, "a", final=False)
        inbox.reply(key, "b", final=False)
        inbox._streams[key] = unsendable = _Unsendable()  # Private
        assert not inbox.flush()
        assert inbox.pending_count == 0
        assert _closed(unsendable)  # no final value: the route raises
        assert inbox._lg.warning.called  # Private
        assert _held(reply) == ["a"]


class TestOnALoop:
    @pytest.mark.asyncio
    async def test_its_blocking_calls_are_refused(self) -> None:
        """Whether or not a call would cross to the subprocess."""
        inbox, requests = _inbox()
        reply = _request(requests, "x")
        for call in (
            lambda: inbox.recv(timeout=0),
            lambda: inbox.reply(1, "a"),
            lambda: inbox.fail(1, ValueError()),
            inbox.flush,
        ):
            with pytest.raises(RuntimeError, match="to_thread"):
                call()
        assert len(requests) == 1  # not taken
        assert _held(reply) == []


class _Unsendable(Chan[Any]):
    """A reply whose send() fails as a proxy's does for a value that does not
    pickle."""

    __slots__ = ()

    def __init__(self) -> None:
        super().__init__(None)

    def send(self, value: Any, timeout: float | None = None, **_: Any) -> None:
        raise TypeError("cannot pickle '_thread.lock' object")


class _UnloadableError(Exception):
    """Pickles, but loads as _UnloadableError(a): b is missing."""

    def __init__(self, a: int, b: int) -> None:
        super().__init__(a)
