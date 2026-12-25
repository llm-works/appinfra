# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service.ready(), retire(), and ScheduledService's tick loop."""

from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from appinfra.service import ScheduledService, Service


class FakeStop:
    """A stop signal that is set after *waits* calls to wait(); never, if None.
    *trace* records its waits, and the ticks of the service it stops."""

    def __init__(self, waits: int | None = None) -> None:
        self._waits_left = waits
        self.trace: list[object] = []

    def is_set(self) -> bool:
        return self._waits_left is not None and self._waits_left <= 0

    def wait(self, timeout: float | None = None) -> bool:
        self.trace.append(("wait", timeout))
        if self._waits_left is not None:
            self._waits_left -= 1
        return self.is_set()


class Ticker(ScheduledService):
    interval = 5.0

    def __init__(self, stop: FakeStop, fails: bool = False) -> None:
        self._lg = MagicMock()
        self.stopping = stop  # type: ignore[assignment]  # what run() reads
        self._fails = fails
        self.ticks = 0

    @property
    def name(self) -> str:
        return "ticker"

    def tick(self) -> None:
        self.ticks += 1
        self.stopping.trace.append("tick")  # type: ignore[attr-defined]
        if self._fails:
            raise RuntimeError("tick fails")


class TestScheduledRun:
    def test_ticks_then_waits_interval_until_stopped(self) -> None:
        stop = FakeStop(waits=3)
        Ticker(stop).run()
        assert stop.trace == ["tick", ("wait", 5.0)] * 3

    def test_a_service_stopped_before_its_run_never_ticks(self) -> None:
        svc = Ticker(FakeStop(waits=0))
        svc.run()
        assert svc.ticks == 0

    def test_a_failing_tick_ends_the_run_with_its_error(self) -> None:
        stop = FakeStop()
        svc = Ticker(stop, fails=True)
        with pytest.raises(RuntimeError, match="tick fails"):
            svc.run()
        assert stop.trace == ["tick"]


class Idle(Service):
    def __init__(self) -> None:
        self._lg = MagicMock()

    @property
    def name(self) -> str:
        return "idle"

    def run(self) -> None:
        pass


class TestReady:
    def test_it_announces_the_run_ready(self) -> None:
        svc = Idle()
        svc._announce = MagicMock()  # type: ignore[method-assign]
        svc.ready()
        svc._announce.assert_called_once_with()

    @pytest.mark.parametrize("call", [Service.ready, Service.retire])
    def test_outside_a_run_it_is_refused(self, call: Callable[[Service], None]) -> None:
        with pytest.raises(RuntimeError, match="'idle' is not running here"):
            call(Idle())
