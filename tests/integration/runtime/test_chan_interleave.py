# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Chan under random interleavings of senders, receivers and a close.

Every round checks: each value whose send returned is received exactly once,
and one whose send raised ClosedError never; each sender's values reach each
receiver in send order; every receiver ends on ClosedError, nothing received
after the close drains; every actor ends, and nothing is left behind."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Iterator

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import Chan, ChanClosedError, Runtime, Target
from tests.helpers.interleave import DUE, Round, rounds
from tests.helpers.runtime import local_config, with_log_thread

SENDERS = 3
PER_SENDER = 20
RECEIVERS = 2
# Rounds per variant: raise them for a soak run
ROUNDS = 50
PROCESS_ROUNDS = 5

Value = tuple[int, int]  # (sender, sequence number)


class Ledger:
    """What a round's actors sent and received, kept per actor."""

    def __init__(self) -> None:
        self.sent: list[list[Value]] = [[] for _ in range(SENDERS)]
        self.refused: list[Value | None] = [None] * SENDERS
        self.got: list[list[Value]] = [[] for _ in range(RECEIVERS)]
        self.closed: list[bool] = [False] * RECEIVERS
        self._senders_left = SENDERS
        self._lock = threading.Lock()
        self.senders_done = threading.Event()

    def sender_done(self) -> None:
        with self._lock:
            self._senders_left -= 1
            if self._senders_left == 0:
                self.senders_done.set()

    def check(self) -> None:
        received = [v for got in self.got for v in got]
        assert len(received) == len(set(received)), "a value was received twice"
        sent = {v for values in self.sent for v in values}
        assert set(received) == sent, "received is not exactly what was sent"
        refused = {v for v in self.refused if v is not None}
        assert not refused & set(received), "a refused send was received"
        for got in self.got:
            for sender in range(SENDERS):
                seqs = [seq for s, seq in got if s == sender]
                assert seqs == sorted(seqs), f"sender {sender} out of order"
        assert all(self.closed), "a receiver did not end on ClosedError"


def _sender(r: Round, ch: Chan[Value], book: Ledger, sender: int) -> Callable[[], None]:
    def send() -> None:
        try:
            for seq in range(PER_SENDER):
                r.jitter()
                try:
                    ch.send((sender, seq), timeout=DUE)
                except ChanClosedError:
                    book.refused[sender] = (sender, seq)
                    return
                book.sent[sender].append((sender, seq))
        finally:
            book.sender_done()

    return send


def _receiver(r: Round, ch: Chan[Value], book: Ledger, i: int) -> Callable[[], None]:
    def receive() -> None:
        while True:
            r.jitter()
            try:
                book.got[i].append(ch.recv(timeout=DUE))
            except ChanClosedError:
                book.closed[i] = True
                return

    return receive


def _closer(r: Round, ch: Chan[Value], book: Ledger, race: bool) -> Callable[[], None]:
    def close() -> None:
        if race:
            for _ in range(r.rng.randrange(PER_SENDER)):
                r.jitter()
        else:
            assert book.senders_done.wait(DUE)
        ch.close()

    return close


class TestInProcess:
    @pytest.mark.parametrize("capacity", [0, 1, 8, None])
    @pytest.mark.parametrize("race", [False, True], ids=["close_after", "close_racing"])
    def test_senders_receivers_and_a_close(self, capacity, race):
        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(capacity)
            book = Ledger()
            for sender in range(SENDERS):
                r.actor(_sender(r, ch, book, sender))
            for i in range(RECEIVERS):
                r.actor(_receiver(r, ch, book, i))
            r.actor(_closer(r, ch, book, race))
            r.run()
            book.check()

        rounds(scenario, ROUNDS)


# The children run this by name: module level, as the start method needs
def send_tagged(out: Chan[Value], sender: int, seed: int) -> int:
    """Send this sender's values on *out*, yielding at random between them;
    how many were sent."""
    rng = random.Random(seed)
    for seq in range(PER_SENDER):
        for _ in range(rng.randrange(4)):
            time.sleep(0)
        out.send((sender, seq), timeout=DUE)
    return PER_SENDER


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: the runtime carries it into each
    child, which a mock cannot be. Its log thread started: one that starts in
    a round would count as left behind by it."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    try:
        yield with_log_thread(runtime)
    finally:
        runtime.cancel().join()


class TestAcrossProcesses:
    @pytest.mark.parametrize("capacity", [0, 1, None])
    def test_senders_in_children_receivers_here(self, rt, capacity):
        """The senders are process tasks, sending through proxies; the Chan,
        its receivers and its close are here."""

        def scenario(r: Round) -> None:
            ch: Chan[Value] = Chan(capacity)
            book = Ledger()

            def child_sender(sender: int) -> Callable[[], None]:
                def send() -> None:
                    try:
                        task = rt.spawn(
                            send_tagged,
                            ch,
                            sender,
                            r.seed + sender,
                            target=Target.ISOLATED,
                        )
                        assert task.wait(DUE) == PER_SENDER
                        book.sent[sender] = [(sender, s) for s in range(PER_SENDER)]
                    finally:
                        book.sender_done()

                return send

            for sender in range(SENDERS):
                r.actor(child_sender(sender))
            for i in range(RECEIVERS):
                r.actor(_receiver(r, ch, book, i))
            r.actor(_closer(r, ch, book, race=False))
            r.run()
            book.check()

        rounds(scenario, PROCESS_ROUNDS)
