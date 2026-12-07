# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A run's aspawn(), cancelled as it fails: a stop cancels the run one time, so
the cancel is what it raises."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.service import lifecycle
from appinfra.service.lifecycle import ChildSpawner
from appinfra.service.messages import Admitted


class Gate:
    """Where a request to the manager waits: *reached* once it does, and let
    go on by *opened*."""

    def __init__(self) -> None:
        self.reached, self.opened = asyncio.Event(), asyncio.Event()

    async def passed(self) -> None:
        self.reached.set()
        await self.opened.wait()


@pytest.fixture
def gate() -> Gate:
    return Gate()


@pytest.fixture
def spawner(monkeypatch: pytest.MonkeyPatch) -> ChildSpawner:
    """The spawner of a run that is not told to stop."""
    run = MagicMock()
    run.token.is_set.return_value = False
    monkeypatch.setattr(lifecycle, "this_task", lambda: run)
    return ChildSpawner(MagicMock(), 1, MagicMock())


async def cancelled_at(gate: Gate, spawner: ChildSpawner) -> Any:
    """What an aspawn() cancelled while it waits at *gate* comes to."""
    spawning = asyncio.create_task(spawner.aspawn(MagicMock()))
    await gate.reached.wait()
    spawning.cancel()
    for _ in range(5):  # the cancel reaches it before the gate opens
        await asyncio.sleep(0)
    gate.opened.set()
    return await spawning


def test_a_cancel_as_the_child_is_refused_is_raised(monkeypatch, gate, spawner):
    async def refused(*args: Any) -> None:
        await gate.passed()
        raise ValueError("running already")

    monkeypatch.setattr(lifecycle, "aask", refused)
    with pytest.raises(asyncio.CancelledError) as raised:
        asyncio.run(cancelled_at(gate, spawner))
    assert isinstance(raised.value.__cause__, ValueError)


def test_a_cancel_as_a_failed_start_is_reported_is_raised(monkeypatch, gate, spawner):
    async def taken_in(*args: Any) -> Admitted:
        return Admitted(MagicMock(), None)

    async def told(*args: Any) -> None:
        await gate.passed()

    def failing(*args: Any) -> None:
        raise RuntimeError("no room")

    monkeypatch.setattr(lifecycle, "aask", taken_in)
    monkeypatch.setattr(lifecycle, "atell", told)
    monkeypatch.setattr(ChildSpawner, "_start", failing)
    with pytest.raises(asyncio.CancelledError) as raised:
        asyncio.run(cancelled_at(gate, spawner))
    assert isinstance(raised.value.__cause__, RuntimeError)
