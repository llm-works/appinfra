# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An rt-io for tests that open links in this process."""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

from appinfra.runtime.io import IO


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
