# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""ThreadRelay: the records the children send, handled on a thread of the
runtime's own."""

from __future__ import annotations

import logging
import pickle
import threading
from typing import Any

import pytest

from appinfra.runtime.relay import ThreadRelay
from tests.helpers.lg import quiet_lg

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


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
