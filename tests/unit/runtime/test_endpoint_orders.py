# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Every order of the events of one call waiting on an Endpoint: its Result
with a value or cancelled, this side's close(), the link's end, and its caller
stopped, gone, or taking the outcome. In each, the caller is woken at most
once and gets the outcome the order gives, a value is neither lost nor given
twice, and a Cancel goes once at most. No thread: each event is called as
rt-io, or the caller's thread, calls it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import MagicMock

import pytest

from appinfra.runtime.chan.endpoint import Endpoint
from appinfra.runtime.chan.errors import ClosedError
from appinfra.runtime.chan.link import (
    Call,
    Cancel,
    Result,
    Return,
    pack,
    unpack,
)
from appinfra.runtime.chan.waiter import Outcome, ThreadWaiter
from appinfra.runtime.errors import StoppedError
from tests.helpers.orders import orders
from tests.helpers.rt_io import NO_CONTROLS, as_rt_io

VALUE = 42

# V: a Result with a value arrives; N: a cancelled Result arrives; C: this
# side's close(); E: the link ends; S: the caller is stopped; G: the caller
# leaves (an interrupt); T: the caller takes its outcome
ANSWERS = "VN"


def possible(order: str) -> bool:
    """Whether the events can come in *order*.

    The home answers once, and cancelled only after a Cancel reached it,
    posted while the call waited; no frame comes once the link has ended. The
    caller takes its outcome, once woken, or leaves; nothing comes from it
    after either."""
    at = order.index
    answers = [e for e in order if e in ANSWERS]
    if len(answers) > 1 or ("T" in order) == ("G" in order):
        return False
    caller_done = at("T") if "T" in order else at("G")
    if "S" in order and at("S") > caller_done:
        return False
    if "E" in order and answers and at(answers[0]) > at("E"):
        return False
    posted = cancel_posted_at(order)
    if "N" in order and (posted is None or posted > at("N")):
        return False
    if "T" in order:
        woke = first(order, "VNCE")
        return woke is not None and woke < at("T")
    return True


def first(order: str, events: str) -> int | None:
    """The index of the first of *events* in *order*, if any."""
    return next((i for i, e in enumerate(order) if e in events), None)


def cancel_posted_at(order: str) -> int | None:
    """Where the Cancel is posted: at the first stop or leave while the call
    still waits for its Result and the link is open."""
    ended = first(order, "VNCE")
    leave = first(order, "SG")
    if leave is None or (ended is not None and ended < leave):
        return None
    return leave


# Each possible order of the events
ORDERS = orders(
    (("", "V", "N"), ("", "C", "E", "CE"), ("T", "G", "ST", "SG")), possible
)


@dataclass(frozen=True)
class Expected:
    """What an order gives the caller, and what goes to the other side."""

    settles: int  # times the caller's waiter is woken
    outcome: object  # VALUE, or the error class the caller gets; None if gone
    cancels: int
    returns: int  # the value given back to its home


def expected(order: str) -> Expected:
    """The oracle: what *order* gives, from the Endpoint's documented rules."""
    at = order.index
    ended = first(order, "CE")
    answer = next((e for e in order if e in ANSWERS), None)
    answered = answer is not None and (ended is None or at(answer) < ended)
    terminal = first(order, "VNCE")
    gone_first = "G" in order and terminal is not None and at("G") < terminal
    gone_waiting = "G" in order and terminal is None
    woken = terminal is not None and not gone_first and not gone_waiting
    outcome: object = None
    returns = 0
    if "T" in order:
        if answered and answer == "V":
            outcome = VALUE
        elif answered:
            outcome = StoppedError
        else:
            outcome = ClosedError
    elif answered and answer == "V":  # the caller left: the value goes back
        given_back_at = max(at("G"), at("V"))
        returns = int(ended is None or ended > given_back_at)
    return Expected(
        settles=int(woken),
        outcome=outcome,
        cancels=int(cancel_posted_at(order) is not None),
        returns=returns,
    )


class Counted(ThreadWaiter):
    """A caller's waiter that counts its wakes."""

    __slots__ = ("woken",)

    def __init__(self) -> None:
        super().__init__()
        self.woken = 0

    def settle(self, outcome: Outcome) -> None:
        self.woken += 1
        super().settle(outcome)


class Run:
    """An Endpoint over a fake link and rt-io, with one recv() waiting on it:
    its Call written by the caller if *direct*, else queued for rt-io."""

    def __init__(self, direct: bool) -> None:
        self.queued: list[Callable[[], None]] = []
        io = MagicMock()
        io.call_soon.side_effect = self.queued.append
        io.on_thread.return_value = False
        self.conn = MagicMock()
        self.conn.send_now.return_value = direct
        end = MagicMock()
        end.open.return_value = self.conn
        self.controls = MagicMock(wraps=NO_CONTROLS)
        peers = MagicMock(wire="pickle")  # the frames sent are read by unpack()
        self.endpoint = Endpoint(MagicMock(), io, end, self.controls, peers, 1)
        _, self.on_payload, self.on_close = end.open.call_args.args
        self.waiter = Counted()
        self.pending = self.endpoint._start(5, "recv", (), None, self.waiter)
        self.outcome: object = None
        self.events: dict[str, Callable[[], None]] = {
            "V": lambda: self._frame(
                Result(self.pending.call_id, self._value(), seq=1)
            ),
            "N": lambda: self._frame(Result(self.pending.call_id, cancelled=True)),
            "C": self.endpoint.close,
            "E": self._link_ended,
            "S": lambda: self.endpoint._leave(self.pending, Outcome.STOPPED),
            "G": lambda: self.endpoint._leave(self.pending, Outcome.GONE),
            "T": self._take,
        }

    def play(self, event: str) -> None:
        """Run *event*, then what it queued for rt-io, as rt-io would."""
        self.events[event]()
        while self.queued:
            with as_rt_io():
                self.queued.pop(0)()

    def sent(self, kind: type) -> int:
        """How many frames of *kind* went on the link."""
        return sum(isinstance(f, kind) for f in self._frames())

    def first(self) -> object:
        """The first frame that went on the link, or None."""
        return next(iter(self._frames()), None)

    def _frames(self) -> list[object]:
        return [unpack(c.args[0]) for c in self.conn.send.call_args_list]

    def _value(self) -> bytes:
        return self.endpoint._codec.encode(VALUE)  # Private

    def _frame(self, frame: Result) -> None:
        with as_rt_io():
            self.on_payload(self.conn, pack(frame))

    def _link_ended(self) -> None:
        with as_rt_io():
            self.on_close(self.conn)

    def _take(self) -> None:
        try:
            self.outcome = self.endpoint._kept(self.pending)
        except (StoppedError, ClosedError) as e:
            self.outcome = type(e)


@pytest.mark.parametrize("direct", [True, False], ids=["written", "queued"])
@pytest.mark.parametrize("order", ORDERS)
def test_the_call_ends_as_the_order_gives(order: str, direct: bool) -> None:
    want, run = expected(order), Run(direct)
    for event in order:
        run.play(event)
    assert run.waiter.woken == want.settles
    assert run.outcome == want.outcome
    # Written by its caller, or queued: then sent once, ahead of what follows
    # it, unless this side closed or the link ended before rt-io got to it
    queued = not direct and order[0] not in "CE"
    assert run.sent(Call) == int(queued)
    assert not queued or isinstance(run.first(), Call)
    assert run.sent(Cancel) == want.cancels
    assert run.sent(Return) == want.returns
    assert run.controls.link_ended.call_count == int("E" in order)
    assert run.conn.close.call_count == int("C" in order or "E" in order)


def test_every_kind_of_order_is_played() -> None:
    """Each answer and end on either side of the caller's stop and leave, and
    none that cannot come."""
    played = set(ORDERS)
    assert {"VT", "SNT", "CT", "ET", "VCT", "CVT", "VET"} <= played
    assert {"GV", "VG", "SGN", "GN", "CG", "GC", "G"} <= played
    assert not {"EV", "NT", "TV", "VTS", "VNT", "T"} & played
