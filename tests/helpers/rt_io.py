# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An rt-io for tests that open links in this process, a stand-in for one that
runs a call at once, and controls for an endpoint whose link carries no
process task's run."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

from appinfra.runtime.chan import waiter
from appinfra.runtime.chan.link import Control
from appinfra.runtime.io import IO


class NoControls:
    """An endpoint's controls that take nothing: no task runs over its link."""

    def control(self, frame: Control) -> None:
        """Nothing: no Stop or Report comes on such a link."""

    def link_ended(self) -> None:
        """Nothing: no task waits for the link."""


NO_CONTROLS = NoControls()


@contextmanager
def as_rt_io() -> Iterator[None]:
    """Run the block as rt-io would: functions marked on_io pass, and waits
    are refused."""
    waiter._thread.serves_io = True
    try:
        yield
    finally:
        waiter._thread.serves_io = False


def run_as_rt_io(fn: Callable[[], None]) -> None:
    """Call *fn* at once, as rt-io would: a task's post() for tests."""
    with as_rt_io():
        fn()


@contextmanager
def running_io() -> Iterator[IO]:
    """A started IO, stopped on exit: every connection it still serves is
    closed then."""
    io = IO(MagicMock())
    io.start()
    try:
        yield io
    finally:
        io.stop()
