# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Peers learns of rt-io's end, however soon after its registration it comes."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import MagicMock

from appinfra.runtime.chan.peers import Peers
from tests.helpers.rt_io import WIRE


class _EndingIO(MagicMock):
    """An IO that ends as it takes an end callback: it runs it, then says it took it."""

    def at_end(self, fn: Callable[[], None]) -> bool:
        fn()
        return True


def test_an_end_as_peers_registers_leaves_it_gone() -> None:
    peers = Peers(MagicMock(), _EndingIO(), 1, WIRE)
    assert peers._io_gone  # Private: what take() waits on
