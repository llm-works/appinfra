# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Chan.call(): one timeout for the request's making, its send and the wait."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import appinfra.runtime.chan.deadline as deadline_module
from appinfra.runtime import Chan, ChanReply

TIMEOUT = 1.0


class _Clock:
    """A monotonic clock that moves only when told to."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _Spy(Chan[Any]):
    """Records the timeout each send is given, then times out."""

    def __init__(self) -> None:
        super().__init__(0)
        self.timeouts: list[float | None] = []

    def send(
        self, value: Any, timeout: float | None = None, *, stop: Any = None
    ) -> None:
        self.timeouts.append(timeout)
        raise TimeoutError("channel not ready")

    async def asend(
        self, value: Any, timeout: float | None = None, *, stop: Any = None
    ) -> None:
        self.send(value, timeout)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    # The deadline helpers' clock alone, not time.monotonic for the process
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=clock))
    return clock


def _spending(clock: _Clock) -> Any:
    """A make() that takes the whole timeout to build its request."""

    def make(reply: ChanReply[int]) -> ChanReply[int]:
        clock.now += TIMEOUT
        return reply

    return make


def test_call_sends_with_what_make_left(clock: _Clock) -> None:
    chan = _Spy()
    with pytest.raises(TimeoutError):
        chan.call(_spending(clock), TIMEOUT)
    assert chan.timeouts == [0.0]


def test_acall_refuses_a_negative_timeout_before_anything(clock: _Clock) -> None:
    """As call(): ValueError, with no request made and nothing sent."""
    chan = _Spy()
    made: list[ChanReply[int]] = []
    coro = chan.acall(made.append, -1)  # Driven by hand: nothing suspends
    with pytest.raises(ValueError, match="timeout"):
        coro.send(None)
    assert made == [] and chan.timeouts == []


def test_acall_sends_with_what_make_left(clock: _Clock) -> None:
    chan = _Spy()
    coro = chan.acall(_spending(clock), TIMEOUT)  # Driven by hand: nothing suspends
    with pytest.raises(TimeoutError):
        coro.send(None)
    assert chan.timeouts == [0.0]
