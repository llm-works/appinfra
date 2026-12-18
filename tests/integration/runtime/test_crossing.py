# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Crossing.after_drained(): a run's end follows the child's log records,
however long their handling takes."""

from __future__ import annotations

import logging
import pickle
import threading

from appinfra.runtime.core.cross import Crossing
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


def test_the_end_follows_the_records_however_long_they_take() -> None:
    """The relay is held on the first record as the link ends: close() does
    not wait for it, and the callback runs once all three are handled."""
    lg = quiet_lg()
    slow = SlowFirst()
    lg.addHandler(slow)
    relay = ThreadRelay(lg)
    seen: list[list[str]] = []
    done = threading.Event()
    try:
        with running_io() as io:
            crossing = Crossing(lg, io, relay, NO_CONTROLS)
            for i in range(3):  # as rt-io delivers the child's Log frames
                record = logging.LogRecord(
                    "t", logging.WARNING, "t.py", i, f"r{i}", (), None
                )
                relay.deliver(pickle.dumps(record))
            assert slow.entered.wait(DUE)
            crossing.close()  # the child's end released: the link ends at once
            crossing.after_drained(
                lambda: (seen.append(list(slow.handled)), done.set())
            )
        assert not done.is_set()  # held behind the records, rt-io stopped or not
        slow.go.set()
        assert done.wait(DUE)
        assert seen == [["r0", "r1", "r2"]]
    finally:
        slow.go.set()
        relay.close(DUE)
