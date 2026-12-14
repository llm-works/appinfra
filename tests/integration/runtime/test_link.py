# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The link between two processes, and its home side: calls on a Chan homed
on one side, handed to the home here as a proxy's frames are."""

from __future__ import annotations

import contextlib
import gc
import os
import pickle
import queue
import threading
import time
import weakref
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from appinfra.runtime import Chan, Runtime, Target
from appinfra.runtime.chan import ClosedError
from appinfra.runtime.chan.home import Home
from appinfra.runtime.chan.io import IO, Conn
from appinfra.runtime.chan.link import (
    Call,
    Cancel,
    Codec,
    LinkEnd,
    Release,
    Result,
    Return,
    Taken,
    link,
)
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import running_io
from tests.helpers.runtime import local_config

# Seconds a frame expected now may take: the failure path, not a wait
DUE = 5.0


# The child imports these by name: module level, as the spawn method needs


class _Payload:
    """A value whose copy at the home a test can watch being freed."""


class _Held:
    """A value only a home's parked call holds, watched for by its class."""


def _raise_locked() -> Any:
    """Decoding a _RaisesLocked: raises an error that cannot be pickled."""
    error = ValueError("holds a lock")
    error.lock = threading.Lock()  # type: ignore[attr-defined]
    raise error


class _RaisesLocked:
    """Encodes, but its decoding raises an error holding a lock."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_raise_locked, ())


class _UnprintableError(Exception):
    """An error whose str() raises."""

    def __str__(self) -> str:
        raise ValueError("cannot be printed")


class _UnsendableError(Exception):
    """An error whose pickling raises an _UnprintableError."""

    def __reduce__(self) -> tuple[Any, ...]:
        raise _UnprintableError()


def _raise_unsendable() -> Any:
    """Decoding a _RaisesUnsendable: raises an _UnsendableError."""
    raise _UnsendableError()


class _RaisesUnsendable:
    """Encodes, but its decoding raises an _UnsendableError."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (_raise_unsendable, ())


def _freed(kind: type) -> bool:
    """Whether every instance of *kind* in this process is freed before DUE.
    A poll: nothing signals the moment the last reference goes."""
    deadline = time.monotonic() + DUE
    while time.monotonic() < deadline:
        gc.collect()
        if not any(isinstance(o, kind) for o in gc.get_objects()):
            return True
    return False


def sends_then_closes(end: LinkEnd) -> None:
    """Open the link, send one frame, close it once written."""
    with running_io() as io:
        conn = end.open(io, lambda c, p: None, lambda c: None)
        conn.send(pickle.dumps(Release(1, 1)))
        conn.close()
        conn.closed.wait(DUE)


def sends_then_exits(end: LinkEnd) -> None:
    """Open the link, send one frame, and end the process without a close,
    once the parent acked the frame: a process that exits before its frames
    are written may lose them."""
    acked = threading.Event()
    with running_io() as io:
        conn = end.open(io, lambda c, p: acked.set(), lambda c: acked.set())
        conn.send(pickle.dumps(Release(1, 1)))
        acked.wait(DUE)
        os._exit(0)


@dataclass
class Homed:
    """A home, handed frames by the test as rt-io hands them a link's; its
    Results collected as posted, made ready as rt-io makes them."""

    home: Home
    results: queue.SimpleQueue[Result]
    chan: Chan[Any]
    object_id: int

    def call(self, call_id: int, op: str, *args: Any, timeout: float | None) -> None:
        """Send a call on the homed Chan, its arguments encoded."""
        self.send(Call(call_id, self.object_id, op, CODEC.encode(args), timeout))

    def send(self, frame: Call | Cancel | Release | Return | Taken) -> None:
        """Hand *frame* to the home, as rt-io does on its arrival."""
        self.home.handle(frame)

    def result(self) -> Result:
        """The next Result from the home, made ready, its value decoded."""
        return _decoded(self.home.ready(self.results.get(timeout=DUE)))


# Encodes and decodes the payloads, as an endpoint's codec does without
# process Chans in them
CODEC = Codec()


def _decoded(frame: Any) -> Result:
    """*frame*, a Result, with its value or its error decoded."""
    assert isinstance(frame, Result)
    if frame.error is not None:
        return replace(frame, error=CODEC.decode(frame.error))
    if frame.cancelled:
        return frame
    return replace(frame, value=CODEC.decode(frame.value))


def _homed(io: IO, capacity: int) -> Homed:
    """A home with a Chan of *capacity* registered, its Results collected,
    its deadlines kept by *io*."""
    results: queue.SimpleQueue[Result] = queue.SimpleQueue()
    home = Home(MagicMock(), io, results.put, CODEC)
    chan: Chan[Any] = Chan(capacity)
    return Homed(home, results, chan, home.register(chan))


@pytest.fixture
def homed() -> Iterator[Homed]:
    with running_io() as io:
        made = _homed(io, 1)
        yield made
        made.home.close()


class TestLink:
    def test_an_end_is_opened_or_released_once(self) -> None:
        near, far = link()
        near.release()
        with pytest.raises(RuntimeError, match="already opened or released"):
            near.release()
        with running_io() as io:
            far.open(io, lambda c, p: None, lambda c: None)
            with pytest.raises(RuntimeError, match="already opened or released"):
                far.release()

    @pytest.mark.parametrize("child", [sends_then_closes, sends_then_exits])
    def test_the_other_process_ending_ends_the_link(self, child: Any) -> None:
        """Its frames are delivered first; then the link ends, whether the
        child closed its end or its process just ended."""
        frames: queue.SimpleQueue[Any] = queue.SimpleQueue()
        ended = threading.Event()
        near, far = link()
        with running_io() as io:
            conn = near.open(
                io, lambda c, p: frames.put(pickle.loads(p)), lambda c: ended.set()
            )
            rt = Runtime(quiet_lg(), local_config())
            rt.start()
            try:
                rt.spawn(child, far, target=Target.ISOLATED)
                assert frames.get(timeout=30.0) == Release(1, 1)  # the child has it
                far.release()  # EOF needs every copy of the child's end closed
                # The ack sends_then_exits waits for; sends_then_closes may
                # have closed its end already, which ends the link here
                _ack(conn)
                assert ended.wait(DUE)
                assert frames.empty()
            finally:
                conn.close()
                rt.shutdown()


def _ack(conn: Conn) -> None:
    """Send the child a frame, unless the link has ended already."""
    with contextlib.suppress(ClosedError):
        conn.send(pickle.dumps(Result(0)))


class TestHome:
    def test_a_call_that_can_complete_is_answered_at_once(self, homed: Homed) -> None:
        homed.chan.send(7)
        homed.call(1, "recv", timeout=DUE)
        assert homed.result() == Result(1, value=7, seq=1)
        homed.call(2, "send", 8, timeout=DUE)
        assert homed.result() == Result(2)
        assert homed.chan.recv(timeout=0) == 8

    def test_a_parked_recv_takes_the_next_local_send(self, homed: Homed) -> None:
        homed.call(1, "recv", timeout=DUE)
        homed.chan.send(7)
        assert homed.result() == Result(1, value=7, seq=1)

    def test_a_parked_send_completes_as_room_is_made(self, homed: Homed) -> None:
        homed.chan.send(1)  # full
        homed.call(2, "send", 2, timeout=DUE)
        assert homed.chan.recv(timeout=0) == 1  # its slot goes to the parked send
        assert homed.result() == Result(2)
        assert homed.chan.recv(timeout=0) == 2

    def test_a_call_past_its_deadline_takes_nothing(self, homed: Homed) -> None:
        homed.call(1, "recv", timeout=0.05)
        result = homed.result()
        assert isinstance(result.error, TimeoutError)
        homed.chan.send(7)  # after the timeout: stays in the Chan
        assert homed.chan.recv(timeout=0) == 7

    def test_a_settled_call_is_not_kept_until_its_deadline(self, homed: Homed) -> None:
        """Its waiter, and the value it carried, go as it settles, not when
        its deadline would have passed."""
        homed.chan.send(1)  # full
        homed.call(1, "send", _Payload(), timeout=3600)
        homed.call(2, "recv", timeout=0)  # takes 1; the room goes to call 1
        results = {r.call_id: r for r in (homed.result(), homed.result())}
        assert results == {1: Result(1), 2: Result(2, value=1, seq=1)}
        received = homed.chan.recv(timeout=0)  # the home's copy of the payload
        assert isinstance(received, _Payload)
        gone = weakref.ref(received)
        del received
        gc.collect()
        assert gone() is None

    def test_an_expired_call_is_not_kept_after_its_deadline(self, homed: Homed) -> None:
        """Its waiter, and the value a send carried, go as it times out: the
        timer keeps nothing of it while it waits for the next deadline."""
        homed.chan.send(1)  # full
        homed.call(1, "send", _Held(), timeout=0.05)
        result = homed.result()
        assert result.call_id == 1
        assert isinstance(result.error, TimeoutError)
        # A call after it, with no deadline: the timer goes on waiting, with
        # whatever it still holds
        homed.call(2, "recv", timeout=0)
        assert homed.result().call_id == 2
        assert _freed(_Held)

    def test_an_unbounded_timeout_leaves_the_other_deadlines_kept(
        self, homed: Homed
    ) -> None:
        """A deadline past what a wait can take (inf here) is waited out in
        slices: the timer goes on, and the calls after it still time out."""
        homed.call(1, "recv", timeout=float("inf"))
        for call_id in (2, 3):  # 3 comes once the timer is back at call 1's
            homed.call(call_id, "recv", timeout=0.05)
            result = homed.result()
            assert result.call_id == call_id
            assert isinstance(result.error, TimeoutError)
        homed.chan.send(7)  # call 1 is still parked
        assert homed.result() == Result(1, value=7, seq=1)

    def test_timeout_zero_does_not_park(self, homed: Homed) -> None:
        homed.call(1, "recv", timeout=0)
        assert isinstance(homed.result().error, TimeoutError)
        homed.chan.send(7)
        assert homed.chan.recv(timeout=0) == 7

    def test_a_negative_timeout_is_refused_before_anything_is_taken(
        self, homed: Homed
    ) -> None:
        """As Chan.recv() refuses it: the value stays in the Chan."""
        homed.chan.send(7)
        homed.call(1, "recv", timeout=-1)
        assert isinstance(homed.result().error, ValueError)
        assert homed.chan.recv(timeout=0) == 7

    def test_a_cancelled_call_takes_nothing(self, homed: Homed) -> None:
        homed.call(1, "recv", timeout=None)
        homed.send(Cancel(1))
        assert homed.result() == Result(1, cancelled=True)
        homed.chan.send(7)
        assert homed.chan.recv(timeout=0) == 7

    def test_a_cancel_after_the_hand_over_changes_nothing(self, homed: Homed) -> None:
        """The value was handed over first: its Result stands, and the Cancel
        adds no second one. The sentinel's Result comes next, as results are
        answered in order, so there was none in between."""
        homed.call(1, "recv", timeout=None)
        homed.chan.send(7)
        assert homed.result() == Result(1, value=7, seq=1)
        homed.send(Cancel(1))
        homed.call(2, "recv", timeout=0)  # the sentinel
        assert homed.result().call_id == 2
        assert len(homed.chan) == 0  # the value was not given back either

    def test_a_cancel_before_the_hand_over_leaves_the_value(self, homed: Homed) -> None:
        homed.call(1, "recv", timeout=None)
        homed.send(Cancel(1))
        assert homed.result() == Result(1, cancelled=True)
        homed.chan.send(7)
        homed.call(2, "recv", timeout=0)
        assert homed.result() == Result(2, value=7, seq=1)

    def test_a_result_that_cannot_be_pickled_fails_its_call_alone(
        self, homed: Homed
    ) -> None:
        """Its call gets an error in its place, and the results after it are
        still sent: one bad value does not end the link."""
        homed.chan.send(threading.Lock())
        homed.call(1, "recv", timeout=DUE)
        result = homed.result()
        assert result.call_id == 1
        assert isinstance(result.error, pickle.PicklingError)
        homed.chan.send(7)
        homed.call(2, "recv", timeout=DUE)
        assert homed.result() == Result(2, value=7, seq=2)  # the lock was 1

    def test_values_given_back_are_received_in_their_send_order(self) -> None:
        """Taken by calls whose callers left, and given back out of order:
        received again as sent, before the rest of the buffer."""
        with running_io() as io:
            self._given_back_in_order(_homed(io, 3))

    def _given_back_in_order(self, homed: Homed) -> None:
        """The steps of the test above, on a home with room for three."""
        try:
            for value in (1, 2, 3):
                homed.chan.send(value)
            taken = []
            for call_id in (1, 2):
                homed.call(call_id, "recv", timeout=DUE)
                # Its value as encoded, as a Return sends it
                taken.append(homed.home.ready(homed.results.get(timeout=DUE)))
            assert [(_decoded(r).value, r.seq) for r in taken] == [(1, 1), (2, 2)]
            for call_id, result in reversed(list(enumerate(taken, 1))):
                homed.send(Return(homed.object_id, result.value, result.seq, call_id))
            homed.call(3, "recv", timeout=0)  # after both Returns
            assert homed.result() == Result(3, value=1, seq=1)
            assert [homed.chan.recv(timeout=0) for _ in range(2)] == [2, 3]
        finally:
            homed.home.close()

    def test_a_chan_handed_over_twice_has_one_id(self, homed: Homed) -> None:
        assert homed.home.register(homed.chan) == homed.object_id

    def test_a_chan_is_dropped_once_every_handing_over_is_released(
        self, homed: Homed
    ) -> None:
        """Handed over twice, released once: a release can cross a second
        handing over still on its way, so the Chan stays until both are."""
        homed.home.register(homed.chan)
        homed.send(Release(homed.object_id, 1))
        homed.call(1, "recv", timeout=0)
        assert isinstance(homed.result().error, TimeoutError)  # still there
        homed.send(Release(homed.object_id, 1))
        homed.call(2, "recv", timeout=0)
        assert isinstance(homed.result().error, ClosedError)

    def test_arguments_that_cannot_be_decoded_fail_their_call_alone(
        self, homed: Homed
    ) -> None:
        """The frame arrives, so the call is answered: with the error, and
        the calls after it go on."""
        homed.send(Call(1, homed.object_id, "send", b"not a pickle", DUE))
        assert homed.result().error is not None
        homed.call(2, "len", timeout=DUE)
        assert homed.result() == Result(2, value=0)

    def test_an_error_that_cannot_be_pickled_crosses_as_one_naming_it(
        self, homed: Homed
    ) -> None:
        """The decoding of the arguments raises an error holding a lock: the
        call is still answered, with a RuntimeError naming the error."""
        homed.call(1, "send", _RaisesLocked(), timeout=DUE)
        error = homed.result().error
        assert isinstance(error, RuntimeError)
        assert "error not picklable: ValueError" in str(error)
        homed.call(2, "len", timeout=DUE)
        assert homed.result() == Result(2, value=0)

    def test_a_failure_that_cannot_be_printed_fails_its_call_alone(
        self, homed: Homed
    ) -> None:
        """The error cannot be pickled, and the failure to pickle it cannot be
        printed: the call is still answered, naming both by type, and the
        results after it are still sent."""
        homed.call(1, "send", _RaisesUnsendable(), timeout=DUE)
        error = homed.result().error
        assert isinstance(error, RuntimeError)
        assert str(error) == "error not picklable: _UnsendableError: _UnprintableError"
        homed.call(2, "len", timeout=DUE)
        assert homed.result() == Result(2, value=0)

    def test_a_result_that_cannot_be_sent_fails_its_call_alone(
        self, homed: Homed
    ) -> None:
        """Whatever fails as a Result is made ready for the link: that call
        gets an error, and the Results after it go on."""
        encoded = homed.home._encoded

        def fails_first(result: Result) -> Result:
            if result.call_id == 1:
                raise OSError("no room")
            return encoded(result)

        with patch.object(homed.home, "_encoded", side_effect=fails_first):
            homed.call(1, "len", timeout=DUE)
            error = homed.result().error
            homed.call(2, "len", timeout=DUE)
            assert homed.result() == Result(2, value=0)
        assert isinstance(error, RuntimeError)
        assert str(error) == "result could not be sent: OSError: no room"

    def test_a_released_chan_is_closed_to_calls(self, homed: Homed) -> None:
        homed.send(Release(homed.object_id, 1))
        homed.call(1, "recv", timeout=DUE)
        assert isinstance(homed.result().error, ClosedError)

    def test_a_close_ends_the_parked_calls(self, homed: Homed) -> None:
        homed.call(1, "recv", timeout=None)
        homed.call(2, "close", timeout=None)
        results = {r.call_id: r for r in (homed.result(), homed.result())}
        assert isinstance(results[1].error, ClosedError)
        assert results[2] == Result(2)
        homed.call(3, "send", 1, timeout=DUE)
        assert isinstance(homed.result().error, ClosedError)

    def test_a_home_closed_ends_its_parked_calls_quietly(self, homed: Homed) -> None:
        """The link ended: no one is left to answer, and a local send that
        would have woken a parked call just buffers its value."""
        homed.call(1, "recv", timeout=None)
        homed.call(2, "recv", timeout=0)  # once answered, call 1 is parked
        assert homed.result().call_id == 2
        homed.home.close()
        homed.chan.send(7)
        assert homed.chan.recv(timeout=0) == 7

    def test_a_call_parking_after_the_home_closed_takes_nothing(
        self, homed: Homed
    ) -> None:
        """The window between a call finding its Chan and parking in it: a
        close there refuses the call, which would otherwise wait in the Chan
        for a value whose Result no one reads."""
        homed.home.close()
        call = Call(1, homed.object_id, "recv", CODEC.encode(()), None)
        with pytest.raises(ClosedError):
            homed.home._park(call, homed.chan, ())  # Private: the park in that window
        homed.chan.send(7)
        assert homed.chan.recv(timeout=0) == 7


class TestInFlightAtTheHome:
    """A receive's value posted to the other side is in flight at the home
    until that side keeps it (Taken) or gives it back (Return): a closed
    Chan is drained only once none is. A value that never crosses, or a
    link that ends, takes it out of flight."""

    @staticmethod
    def _answered(homed: Homed) -> Result:
        """A receive parked on the homed Chan(0), handed 7, the Chan then
        closed: its Result, as encoded for the link."""
        homed.call(1, "recv", timeout=DUE)
        homed.chan.send(7, timeout=0)  # handed to the parked call
        result = homed.home.ready(homed.results.get(timeout=DUE))
        homed.chan.close()
        return result

    def test_a_closed_chan_is_drained_once_the_value_is_taken(self) -> None:
        with running_io() as io:
            homed = _homed(io, 0)
            try:
                assert _decoded(self._answered(homed)) == Result(1, value=7, seq=1)
                with pytest.raises(TimeoutError):  # not drained: 7 may come back
                    homed.chan.recv(timeout=0)
                homed.send(Taken(1))
                with pytest.raises(ClosedError):
                    homed.chan.recv(timeout=0)
            finally:
                homed.home.close()

    def test_a_value_given_back_after_the_close_is_received(self) -> None:
        with running_io() as io:
            homed = _homed(io, 0)
            try:
                result = self._answered(homed)
                homed.send(Return(homed.object_id, result.value, result.seq, 1))
                assert homed.chan.recv(timeout=0) == 7
                with pytest.raises(ClosedError):
                    homed.chan.recv(timeout=0)
            finally:
                homed.home.close()

    def test_a_receive_answered_at_once_is_in_flight_too(self, homed: Homed) -> None:
        homed.chan.send(5)
        homed.call(1, "recv", timeout=0)
        assert homed.result() == Result(1, value=5, seq=1)
        homed.chan.close()
        with pytest.raises(TimeoutError):
            homed.chan.recv(timeout=0)
        homed.send(Taken(1))
        with pytest.raises(ClosedError):
            homed.chan.recv(timeout=0)

    def test_the_link_ending_takes_what_is_in_flight(self) -> None:
        """Its peer gone, the values posted to it are not coming back."""
        with running_io() as io:
            homed = _homed(io, 0)
            self._answered(homed)
            homed.home.close()
            with pytest.raises(ClosedError):
                homed.chan.recv(timeout=0)

    def test_a_value_that_cannot_cross_is_not_in_flight(self, homed: Homed) -> None:
        """Its encoding fails its call: the value is lost at the home."""
        homed.chan.send(lambda: None)
        homed.call(1, "recv", timeout=0)
        assert isinstance(homed.result().error, pickle.PicklingError)
        homed.chan.close()
        with pytest.raises(ClosedError):
            homed.chan.recv(timeout=0)

    def test_a_value_given_back_to_a_released_object_is_dropped(self) -> None:
        """No proxy is left to receive it: dropped, and out of flight."""
        with running_io() as io:
            homed = _homed(io, 0)
            try:
                result = self._answered(homed)
                homed.home.release(homed.object_id, 1)
                homed.send(Return(homed.object_id, result.value, result.seq, 1))
                with pytest.raises(ClosedError):
                    homed.chan.recv(timeout=0)
            finally:
                homed.home.close()
