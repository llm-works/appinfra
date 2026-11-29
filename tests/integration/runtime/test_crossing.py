# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Crossing.close(): a child's log records are all handled, though their
handling outlasts the wait the run's end gives it."""

from __future__ import annotations

import logging
import multiprocessing as mp
import threading

import pytest

from appinfra.runtime.chan import crossing as crossing_module
from appinfra.runtime.chan.crossing import Crossing
from tests.helpers.lg import quiet_lg
from tests.helpers.rt_io import NO_CONTROLS, running_io

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 10.0


def test_records_handled_after_the_wait_are_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler is still on the first record when close() runs, and the
    run's end does not wait at all: close() returns, the rest are handled
    after it, and only then is the queue closed."""
    monkeypatch.setattr(crossing_module, "_DRAIN_WAIT", 0)
    with running_io() as io:
        crossing = Crossing(quiet_lg(), io, mp.get_context("spawn"), NO_CONTROLS)
        _drain_after_close(crossing)


def _drain_after_close(crossing: Crossing) -> None:
    """The steps of the test above, the crossing's link served by rt-io: its
    close() waits for the link's end, which releasing the child's unused end
    gives at once."""
    records, listener = crossing._queue, crossing._listener
    assert listener is not None
    handled: list[str] = []
    entered, release = threading.Event(), threading.Event()

    def slow_first(record: logging.LogRecord) -> None:
        if not handled:
            entered.set()
            release.wait(DUE)
        handled.append(record.getMessage())

    listener._handle_record = slow_first  # type: ignore[method-assign]
    for i in range(3):
        records.put(logging.LogRecord("t", logging.INFO, "t.py", i, f"r{i}", (), None))
    assert entered.wait(DUE)
    crossing.close()
    closers = [t for t in threading.enumerate() if t.name == "crossing-close"]
    assert len(closers) == 1
    assert not records._closed
    release.set()
    closers[0].join(DUE)
    assert not closers[0].is_alive()
    assert handled == ["r0", "r1", "r2"]
    assert records._closed
