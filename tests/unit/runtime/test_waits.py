# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Which tasks' waits a watcher is told of."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable
from unittest.mock import MagicMock, call

import pytest

from appinfra.runtime.chan import waiter as waiter_module
from appinfra.runtime.chan.waiter import (
    LoopWaiter,
    Outcome,
    ThreadWaiter,
    apark,
    park,
)
from appinfra.runtime.chan.waits import (
    Watcher,
    current_watcher,
    waiting,
    watched_by,
)
from appinfra.runtime.until import _until

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 5.0

# What a watcher is told of one wait
WAITED = [call.wait_began(), call.wait_ended()]


def watcher() -> MagicMock:
    """A watcher that keeps the calls it gets."""
    return MagicMock(spec=Watcher)


class TestWatchedBy:
    def test_nothing_watches_a_wait_outside_the_block(self) -> None:
        with watched_by(watcher()):
            pass
        assert current_watcher() is None
        with waiting():
            pass

    def test_a_context_made_in_the_block_is_watched(self) -> None:
        """The task's, and that of a task it spawns: a copy of its context."""
        watching = watcher()
        with watched_by(watching):
            task = contextvars.copy_context()
        inner = task.run(contextvars.copy_context)
        assert inner.run(current_watcher) is watching
        with inner.run(waiting):
            assert watching.mock_calls == [call.wait_began()]
        assert watching.mock_calls == WAITED

    def test_a_wait_that_raises_has_ended(self) -> None:
        watching = watcher()
        with pytest.raises(ValueError), watched_by(watching), waiting():
            raise ValueError("boom")
        assert watching.mock_calls == WAITED


class Scripted(ThreadWaiter):
    """A waiter whose wait()s return at once, with what they were given."""

    __slots__ = ("woken", "timeouts")

    def __init__(self, *woken: bool) -> None:
        super().__init__()
        self.woken = list(woken)
        self.timeouts: list[float | None] = []

    def wait(self, timeout: float | None) -> bool:
        self.timeouts.append(timeout)
        return self.woken.pop(0)


class TestPark:
    """A wait is told of once it has lasted."""

    def test_one_that_ends_soon_is_not_told_of(self) -> None:
        watching = watcher()
        with watched_by(watching):
            park(Scripted(True), MagicMock(), None, None)
        assert watching.mock_calls == []

    def test_one_that_lasts_is(self) -> None:
        watching, waiter = watcher(), Scripted(False, True)
        with watched_by(watching):
            park(waiter, MagicMock(), None, None)
        assert watching.mock_calls == WAITED
        assert waiter.timeouts == [waiter_module._BRIEF, None]

    def test_one_that_lasts_still_ends_at_its_timeout(self) -> None:
        waiter, leave = Scripted(False, False), MagicMock()
        with watched_by(watcher()):
            park(waiter, leave, 1.0, None)
        assert sum(t for t in waiter.timeouts if t) == pytest.approx(1.0)
        leave.assert_called_once_with(Outcome.TIMEOUT)

    def test_one_that_may_not_last_is_not_told_of(self) -> None:
        """Its timeout ends it before."""
        watching, leave = watcher(), MagicMock()
        with watched_by(watching):
            park(Scripted(False), leave, waiter_module._BRIEF / 2, None)
        assert watching.mock_calls == []
        leave.assert_called_once_with(Outcome.TIMEOUT)


class TestApark:
    """As TestPark, awaited."""

    def test_one_that_ends_soon_is_not_told_of(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(waiter_module, "_BRIEF", 3600.0)
        watching = watcher()

        async def main() -> None:
            loop = asyncio.get_running_loop()
            waiter = LoopWaiter(loop)
            loop.call_soon(waiter.wake)
            await apark(waiter, MagicMock(), None, None)

        with watched_by(watching):
            asyncio.run(main())
        assert watching.mock_calls == []

    def test_one_that_ended_before_the_telling_was_due_is_not_told_of(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As on a busy loop, which gets to both in one turn: the wake first."""
        monkeypatch.setattr(waiter_module, "_BRIEF", 0.0)
        watching = watcher()

        async def main() -> None:
            loop = asyncio.get_running_loop()
            waiter = LoopWaiter(loop)
            loop.call_soon(waiter.wake)
            await apark(waiter, MagicMock(), None, None)

        with watched_by(watching):
            asyncio.run(main())
        assert watching.mock_calls == []

    def test_one_that_lasts_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Woken by the telling: it ends only if told of."""
        monkeypatch.setattr(waiter_module, "_BRIEF", 0.0)
        watching = watcher()

        async def main() -> None:
            waiter = LoopWaiter(asyncio.get_running_loop())
            watching.wait_began.side_effect = waiter.wake
            await asyncio.wait_for(apark(waiter, MagicMock(), None, None), DUE)

        with watched_by(watching):
            asyncio.run(main())
        assert watching.mock_calls == WAITED


class TestUntil:
    def test_a_wait_is_told_of(self) -> None:
        watching = watcher()

        def woken_at_once(wake: Callable[[], None]) -> MagicMock:
            wake()
            return MagicMock()  # what unregisters it

        with watched_by(watching):
            assert asyncio.run(_until(woken_at_once, lambda: False, None))
        assert watching.mock_calls == WAITED

    def test_one_that_need_not_wait_is_not(self) -> None:
        watching = watcher()
        with watched_by(watching):
            assert asyncio.run(_until(MagicMock(), lambda: True, None))
        assert watching.mock_calls == []
