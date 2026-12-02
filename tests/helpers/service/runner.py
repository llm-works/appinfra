# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service for the runner tests, a wait for what no event signals, and a
count of the waits begun on a runner."""

import time
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.service import Runner, Service


def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll *condition* until it holds; False once *timeout* passes. For changes
    no event signals, such as a service leaving the runtime."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def counts_waits(
    monkeypatch: pytest.MonkeyPatch, runner: Runner, done: Callable[[], bool]
) -> list[None]:
    """A list that grows by one as each wait on *runner* until *done* begins,
    *done* one of its own checks (runner._left: a stop_service() of it,
    runner._gone: a result()). The runtime's condition is shared by every
    wait in it, so its waiter count cannot tell these apart. Private:
    Runner._wait."""
    waits: list[None] = []
    wait = Runner._wait

    def counted(self: Runner, until: Any, *args: Any, **kwargs: Any) -> bool:
        if self is runner and until == done:
            waits.append(None)
        return wait(self, until, *args, **kwargs)

    monkeypatch.setattr(Runner, "_wait", counted)
    return waits


class SimpleService(Service):
    """Simple test service."""

    def __init__(self, name: str = "test", health_delay: float = 0) -> None:
        self._name = name
        self._lg = MagicMock()
        self._health_delay = health_delay
        self._running = False
        self._healthy = False

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        self._running = True
        if self._health_delay:
            time.sleep(self._health_delay)
        self._healthy = True
        self.stopping.wait()  # each run has its own token; teardown() ends none
        self._running = False
        self._healthy = False

    def is_healthy(self) -> bool:
        return self._healthy
