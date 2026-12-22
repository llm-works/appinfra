# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A timeout of math.inf waits as None does: without a bound; and the main
thread's wait, in slices, ends at its timeout."""

import math

import pytest

from appinfra.runtime.chan import deadline as deadline_module
from appinfra.runtime.chan.deadline import deadline_in, time_left
from appinfra.runtime.chan.waiter import _SLICE, ThreadWaiter


class Clock:
    """A fake clock that is a waiter's lock too: an acquire passes its timeout
    at once, and succeeds from the time *woken_at* on."""

    def __init__(self, woken_at: float = math.inf) -> None:
        self.now, self.woken_at = 0.0, woken_at
        self.acquires: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def acquire(self, timeout: float) -> bool:
        self.acquires.append(timeout)
        self.now = min(self.now + timeout, max(self.now, self.woken_at))
        return self.now >= self.woken_at


def wait_on(clock: Clock, timeout: float | None, mp: pytest.MonkeyPatch) -> bool:
    """A ThreadWaiter's wait() by *clock*, on this thread: the main one."""
    waiter = ThreadWaiter()
    waiter._lock = clock  # type: ignore[assignment]
    mp.setattr(deadline_module, "time", clock)
    return waiter.wait(timeout)


def test_an_infinite_timeout_has_no_deadline() -> None:
    deadline = deadline_in(math.inf)
    assert deadline is None
    assert time_left(deadline) is None


def test_a_thread_waits_an_infinite_timeout_as_none() -> None:
    """A lock refuses math.inf: OverflowError, raised out of every wait."""
    waiter = ThreadWaiter()
    waiter.wake()
    assert waiter.wait(math.inf)


@pytest.mark.parametrize("timeout", [0.0, 0.05, _SLICE, 0.25, 1.0])
def test_the_main_threads_wait_ends_at_its_timeout(
    timeout: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    assert not wait_on(clock, timeout, monkeypatch)
    assert clock.now == pytest.approx(timeout)
    assert max(clock.acquires) <= _SLICE


@pytest.mark.parametrize("timeout", [None, math.inf, 5.0])
def test_the_main_threads_wait_ends_as_it_is_woken(
    timeout: float | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(woken_at=0.55)
    assert wait_on(clock, timeout, monkeypatch)
    assert clock.now == 0.55
    assert max(clock.acquires) <= _SLICE
