# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The relays: the records the children send, handled on a thread of the
runtime's own (ThreadRelay) or on rt-io (InlineRelay)."""

from __future__ import annotations

import logging
import pickle
import threading
from typing import Any

import pytest

from appinfra.runtime.relay import InlineRelay, Relay, ThreadRelay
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

    def test_once_the_thread_has_ended_it_runs_at_once(self) -> None:
        relay = ThreadRelay(quiet_lg())
        relay.deliver(payload("r0"))
        relay.close(DUE)
        thread = relay._thread  # Private: the relay's thread
        assert thread is not None and not thread.is_alive()
        ran: list[str] = []
        relay.after_drained(lambda: ran.append("done"))
        assert ran == ["done"]

    def test_an_inline_relays_runs_at_once(self) -> None:
        ran: list[str] = []
        InlineRelay(quiet_lg()).after_drained(lambda: ran.append("done"))
        assert ran == ["done"]


class FailsFirst(logging.Handler):
    """Keeps the messages it handles; on the first, emit() raises and so does
    handleError(), so the failure escapes the handler."""

    def __init__(self) -> None:
        super().__init__()
        self.handled: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "r0":
            raise RuntimeError("emit failed")
        self.handled.append(record.getMessage())

    def handleError(self, record: logging.LogRecord) -> None:
        raise RuntimeError("handleError failed")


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


class HoldsFirst(logging.Handler):
    """Holds the first record it handles until *go* (not *release*: a
    Handler's release() frees its lock)."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.go = threading.Event(), threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if not self.entered.is_set():
            self.entered.set()
            self.go.wait(DUE)


def test_after_a_close_that_gave_up_it_waits_for_the_thread() -> None:
    """close() stopped waiting while a record is still being handled:
    after_drained()'s callback runs once the thread has handled it."""
    lg = quiet_lg()
    handler = HoldsFirst()
    lg.addHandler(handler)
    relay = ThreadRelay(lg)
    relay.deliver(payload("r0"))
    assert handler.entered.wait(DUE)
    done = threading.Event()
    try:
        relay.close(0)  # gives up at once: the record is held
        relay.after_drained(done.set)
        assert not done.is_set()
    finally:
        handler.go.set()
    assert done.wait(DUE)


class Keeps(logging.Handler):
    """Keeps the messages it handles."""

    def __init__(self) -> None:
        super().__init__()
        self.handled: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.handled.append(record.getMessage())


def test_an_inline_relay_drops_what_comes_after_its_close() -> None:
    lg = quiet_lg()
    handler = Keeps()
    lg.addHandler(handler)
    relay = InlineRelay(lg)
    relay.deliver(payload("r0"))
    relay.close(DUE)
    relay.deliver(payload("r1"))
    assert handler.handled == ["r0"]


@pytest.mark.parametrize("kind", [ThreadRelay, InlineRelay], ids=["thread", "rt-io"])
def test_a_record_whose_handler_fails_does_not_stop_the_next(
    kind: type[ThreadRelay] | type[InlineRelay], capsys: pytest.CaptureFixture[str]
) -> None:
    """A failure escaping a handler is written to stderr, and the relay goes
    on to the next record."""
    lg = quiet_lg()
    handler = FailsFirst()
    lg.addHandler(handler)
    relay: Relay = kind(lg)
    relay.deliver(payload("r0"))
    relay.deliver(payload("r1"))
    assert drained(relay)
    relay.close(DUE)
    assert handler.handled == ["r1"]
    assert "handleError failed" in capsys.readouterr().err


class CloseOnRelease:
    """The relay's lock, which runs relay.close() the first time it is
    released once armed: a close() landing between the check
    after_drained() makes under the lock and what it does after."""

    def __init__(self, relay: ThreadRelay) -> None:
        self._lock = threading.Lock()
        self._relay = relay
        self.armed = False

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *exc: Any) -> None:
        self._lock.release()
        if self.armed:
            self.armed = False
            self._relay.close(DUE)


def test_a_close_during_after_drained_does_not_lose_the_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The callback runs once what was delivered is handled, though close()
    ran while after_drained() was checking the relay."""
    relay = ThreadRelay(quiet_lg())
    relay.deliver(payload("r"))  # starts the thread
    lock = CloseOnRelease(relay)
    monkeypatch.setattr(relay, "_lock", lock)
    lock.armed = True
    assert drained(relay)
