# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An rt-io for tests that open links in this process, and controls for an
endpoint whose link carries no process task's run."""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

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
def running_io() -> Iterator[IO]:
    """A started IO, stopped on exit: every connection it still serves is
    closed then."""
    io = IO(MagicMock())
    io.start()
    try:
        yield io
    finally:
        io.stop()
