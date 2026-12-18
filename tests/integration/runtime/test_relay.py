# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The relay: the records the children send, handled on a thread of the
runtime's own (ThreadRelay)."""

from __future__ import annotations

import logging
import pickle
import threading

from appinfra.runtime.relay import Relay, ThreadRelay
from tests.helpers.lg import quiet_lg

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


def payload(message: str) -> bytes:
    """A record of *message*, pickled as a child sends it."""
    record = logging.LogRecord("t", logging.WARNING, "t.py", 1, message, (), None)
    return pickle.dumps(record)


def drained(relay: Relay) -> bool:
    """Whether after_drained()'s callback ran, waited for DUE at most."""
    done = threading.Event()
    relay.after_drained(done.set)
    return done.wait(DUE)


class TestAfterDrained:
    def test_with_nothing_delivered_the_callback_runs_at_once(self) -> None:
        ran: list[str] = []
        ThreadRelay(quiet_lg()).after_drained(lambda: ran.append("done"))
        assert ran == ["done"]

    def test_it_runs_after_the_records_delivered_before_it(self) -> None:
        lg = quiet_lg()
        handler = Keeps()
        lg.addHandler(handler)
        relay = ThreadRelay(lg)
        seen: list[list[str]] = []
        relay.deliver(payload("r0"))
        relay.deliver(payload("r1"))
        done = threading.Event()
        relay.after_drained(lambda: (seen.append(list(handler.handled)), done.set()))
        assert done.wait(DUE)
        relay.close(DUE)
        assert seen == [["r0", "r1"]]

    def test_once_closed_it_is_dropped_though_no_thread_started(self) -> None:
        relay = ThreadRelay(quiet_lg())
        relay.close(DUE)
        ran: list[str] = []
        relay.after_drained(lambda: ran.append("done"))
        assert ran == []


class ClosesTheRelay(logging.Handler):
    """Closes the relay it handles records for, from its own thread, as a
    handler stopping the runtime does; keeps what the close raised."""

    def __init__(self) -> None:
        super().__init__()
        self.relay: ThreadRelay | None = None
        self.raised: list[BaseException] = []

    def emit(self, record: logging.LogRecord) -> None:
        assert self.relay is not None
        try:
            self.relay.close(DUE)
        except BaseException as e:
            self.raised.append(e)


def test_a_close_from_a_handler_does_not_wait_for_its_own_thread() -> None:
    """On the relay's thread, close() queues the end and returns: the thread
    ends once the handler has."""
    lg = quiet_lg()
    handler = ClosesTheRelay()
    lg.addHandler(handler)
    relay = handler.relay = ThreadRelay(lg)
    relay.deliver(payload("r0"))
    thread = relay._thread  # Private: the relay's thread
    assert thread is not None
    thread.join(DUE)
    assert not thread.is_alive()
    assert handler.raised == []


class Keeps(logging.Handler):
    """Keeps the messages it handles."""

    def __init__(self) -> None:
        super().__init__()
        self.handled: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.handled.append(record.getMessage())
