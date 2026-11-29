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


def test_drained_after_a_close_that_gave_up_waits_for_the_thread() -> None:
    """close() stopped waiting while a record is still being handled:
    drained() is not done until the thread has handled it."""
    lg = quiet_lg()
    handler = HoldsFirst()
    lg.addHandler(handler)
    relay = ThreadRelay(lg)
    relay.deliver(payload("r0"))
    assert handler.entered.wait(DUE)
    try:
        relay.close(0)  # gives up at once: the record is held
        assert not relay.drained(0)
    finally:
        handler.go.set()
    assert relay.drained(DUE)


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
    assert relay.drained(DUE)
    relay.close(DUE)
    assert handler.handled == ["r1"]
    assert "handleError failed" in capsys.readouterr().err


class CloseOnRelease:
    """The relay's lock, which runs relay.close() the first time it is
    released once armed: a close() landing between the check drained()
    makes under the lock and what it does after."""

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


def test_a_close_during_drained_does_not_leave_it_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """drained() returns once what was delivered is handled, though close()
    ran while it was checking the relay: its wait does not run out."""
    relay = ThreadRelay(quiet_lg())
    record = logging.LogRecord("t", logging.WARNING, "t.py", 1, "r", (), None)
    relay.deliver(pickle.dumps(record))  # starts the thread
    lock = CloseOnRelease(relay)
    monkeypatch.setattr(relay, "_lock", lock)
    lock.armed = True
    assert relay.drained(DUE)
