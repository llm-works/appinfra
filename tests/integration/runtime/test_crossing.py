# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Crossing.close(): a child's log records are all handled, though their
handling outlasts the wait the run's end gives it."""

from __future__ import annotations

import logging
import pickle
import threading

import pytest

from appinfra.runtime.core.cross import Crossing
from appinfra.runtime.core.cross import controls as controls_module
from appinfra.runtime.relay import ThreadRelay
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import NO_CONTROLS, running_io

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


class SlowFirst(logging.Handler):
    """Keeps the messages it handles; holds the first until *go* (not
    *release*: a Handler's release() frees its lock)."""

    def __init__(self) -> None:
        super().__init__()
        self.handled: list[str] = []
        self.entered = threading.Event()
        self.go = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if not self.handled:
            self.entered.set()
            self.go.wait(DUE)
        self.handled.append(record.getMessage())


def test_records_handled_after_the_wait_are_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay is still on the first record when close() runs, and the
    run's end does not wait at all: close() returns, and the rest are
    handled after it."""
    monkeypatch.setattr(controls_module, "_DRAIN_WAIT", 0)
    lg = quiet_lg()
    slow = SlowFirst()
    lg.addHandler(slow)
    relay = ThreadRelay(lg)
    with running_io() as io:
        crossing = Crossing(lg, io, relay, NO_CONTROLS)
        for i in range(3):  # as rt-io delivers the child's Log frames
            record = logging.LogRecord(
                "t", logging.WARNING, "t.py", i, f"r{i}", (), None
            )
            relay.deliver(pickle.dumps(record))
        assert slow.entered.wait(DUE)
        crossing.close()  # the child's end released: the link ends at once
    assert slow.handled == []  # close() did not wait for them
    slow.go.set()
    done = threading.Event()
    relay.after_drained(done.set)
    assert done.wait(DUE)
    assert slow.handled == ["r0", "r1", "r2"]
    relay.close(DUE)


def test_after_drained_runs_once_rt_io_stops_first() -> None:
    """The relay is still on a record when rt-io stops, before _DRAIN_WAIT
    has passed: the callback runs then, once; the relay's own call, once the
    record is handled, does not run it again."""
    lg = quiet_lg()
    slow = SlowFirst()
    lg.addHandler(slow)
    relay = ThreadRelay(lg)
    called: list[int] = []
    try:
        with running_io() as io:
            crossing = Crossing(lg, io, relay, NO_CONTROLS)
            record = logging.LogRecord("t", logging.WARNING, "t.py", 0, "r0", (), None)
            relay.deliver(pickle.dumps(record))
            assert slow.entered.wait(DUE)
            crossing.finish()  # the child's end released: the link ends at once
            crossing.after_drained(lambda: called.append(1))
        assert called == [1]  # rt-io stopped: _DRAIN_WAIT not waited out
    finally:
        slow.go.set()
    done = threading.Event()
    relay.after_drained(done.set)
    assert done.wait(DUE)
    assert called == [1]
    relay.close(DUE)
