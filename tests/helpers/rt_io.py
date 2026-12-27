# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An rt-io for tests that open links in this process, a stand-in for one that
runs a call at once, and controls for an endpoint whose link carries no
process task's run."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

from appinfra.runtime.chan.broker import MAIN
from appinfra.runtime.chan.io import IO
from appinfra.runtime.chan.peers import Peers
from appinfra.runtime.chan.waiter import serving_io
from appinfra.runtime.config import ProcessConfig

# The peer an endpoint a test opens is linked to: no process of the test's
PEER = 1
# The wire of the links a test opens: a runtime's own
WIRE = ProcessConfig().wire


def own_peers(io: IO) -> Peers:
    """The links of a process of its own, for one endpoint a test opens."""
    return Peers(MagicMock(), io, MAIN, WIRE)


class NoControls:
    """An endpoint's controls that take nothing: no task runs over its link."""

    def control(self, frame: object) -> None:
        """Nothing: no Stop or Report comes on such a link."""

    def link_ended(self) -> None:
        """Nothing: no task waits for the link."""


NO_CONTROLS = NoControls()


@contextmanager
def as_rt_io() -> Iterator[None]:
    """Run the block as rt-io would: functions marked on_io pass, and waits
    are refused."""
    with serving_io():
        yield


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
