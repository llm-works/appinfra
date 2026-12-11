# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Which tasks' waits a watcher is told of."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable
from unittest.mock import MagicMock, call

from appinfra.runtime.until import _until
from appinfra.runtime.waits import _current_watcher, _waiting, _watched_by


def watcher() -> MagicMock:
    """A watcher that keeps the calls it gets."""
    made = MagicMock()
    made.__exit__.return_value = None  # it swallows no exception
    return made


class TestWatchedBy:
    def test_nothing_watches_a_wait_outside_the_block(self) -> None:
        with _watched_by(watcher()):
            pass
        assert _current_watcher() is None
        with _waiting():
            pass

    def test_a_context_made_in_the_block_is_watched(self) -> None:
        """The task's, and that of a task it spawns: a copy of its context."""
        watching = watcher()
        with _watched_by(watching):
            task = contextvars.copy_context()
        inner = task.run(contextvars.copy_context)
        assert inner.run(_current_watcher) is watching
        with inner.run(_waiting):
            assert watching.mock_calls == [call.__enter__()]
        assert watching.mock_calls[1:] == [call.__exit__(None, None, None)]


class TestUntil:
    def test_a_wait_is_told_of(self) -> None:
        watching = watcher()

        def woken_at_once(wake: Callable[[], None]) -> MagicMock:
            wake()
            return MagicMock()  # what unregisters it

        with _watched_by(watching):
            assert asyncio.run(_until(woken_at_once, lambda: False, None))
        assert watching.__enter__.call_count == watching.__exit__.call_count == 1

    def test_one_that_need_not_wait_is_not(self) -> None:
        watching = watcher()
        with _watched_by(watching):
            assert asyncio.run(_until(MagicMock(), lambda: True, None))
        assert watching.mock_calls == []
