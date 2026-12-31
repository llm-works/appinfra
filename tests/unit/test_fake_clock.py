# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for appinfra.testing's FakeClock and the fake_clock fixture."""

import asyncio
import functools
import sys
import time
import types
from unittest.mock import Mock

import pytest

import appinfra.rate_limit
from appinfra.testing import FakeClock
from appinfra.time import Period, Sched
from tests.helpers.lg import quiet_lg

_MODULE = "fake_clock_target"


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """A module that does `import time` at module level, as project code does."""
    module = types.ModuleType(_MODULE)
    module.time = time  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, _MODULE, module)
    return module


class TestClock:
    """The clock moves only when slept on."""

    def test_sleep_advances_monotonic_by_exactly_the_amount(self):
        clock = FakeClock()
        clock.sleep(2.5)
        assert clock.monotonic() == 1002.5

    def test_negative_sleep_does_not_go_back(self):
        clock = FakeClock()
        clock.sleep(-1.0)
        assert clock.monotonic() == 1000.0

    def test_start(self):
        assert FakeClock(start=5.0).monotonic() == 5.0

    def test_time_starts_at_the_wall_clock(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(time, "time", lambda: 1_700_000_000.0)
        assert FakeClock().time() == 1_700_000_000.0

    def test_time_advances_with_monotonic(self):
        clock = FakeClock()
        wall = clock.time()
        clock.sleep(8.0)
        assert clock.time() == wall + 8.0


class TestPatch:
    """A patched module's `time` reads the clock while the clock is active."""

    def test_module_runs_on_the_clock_inside_the_block(self, target):
        with FakeClock(modules=[_MODULE]) as clock:
            target.time.sleep(8.0)
            assert target.time.monotonic() == clock.monotonic() == 1008.0
            assert target.time.time() == clock.time()

    def test_other_functions_stay_real(self, target):
        with FakeClock(modules=[_MODULE]):
            assert target.time.perf_counter is time.perf_counter

    def test_module_gets_real_time_back_after_the_block(self, target):
        with FakeClock(modules=[_MODULE]):
            pass
        assert target.time is time

    def test_module_gets_real_time_back_after_an_exception(self, target):
        with pytest.raises(ValueError), FakeClock(modules=[_MODULE]):
            raise ValueError("boom")
        assert target.time is time

    def test_patch_inside_the_block(self, target):
        with FakeClock() as clock:
            clock.patch(_MODULE)
            target.time.sleep(5.0)
            assert clock.monotonic() == 1005.0
        assert target.time is time

    def test_patch_outside_the_block_raises(self, target):
        with pytest.raises(RuntimeError, match="outside"):
            FakeClock().patch(_MODULE)
        assert target.time is time

    def test_unknown_module_raises(self):
        with FakeClock() as clock, pytest.raises(ModuleNotFoundError):
            clock.patch("fake_clock_no_such_module")

    def test_module_without_time_raises(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setitem(sys.modules, _MODULE, types.ModuleType(_MODULE))
        with FakeClock() as clock, pytest.raises(AttributeError, match="import time"):
            clock.patch(_MODULE)

    def test_appinfra_modules_on_the_clock_by_default(self):
        with FakeClock() as clock:
            appinfra.rate_limit.time.sleep(3.0)
            assert clock.monotonic() == 1003.0
        assert appinfra.rate_limit.time is time

    def test_a_sched_sleeps_and_triggers_on_one_clock(self):
        """With its sleeps alone on the clock, it would spin until the real time comes."""
        gives_up = Mock(is_set=Mock(side_effect=[False] * 20 + [True]))
        sched = Sched(quiet_lg(), Period.MINUTELY, "30", sleep_interval=30)
        with FakeClock() as clock:
            triggered = next(sched.run(stop=gives_up), None)
            assert triggered == clock.time()

    def test_coroutines_waiting_at_once_end_in_the_order_they_are_due(self):
        """The clock goes to each one's time in turn, not on by the sum of them."""

        async def run() -> list[tuple[str, float]]:
            ended = []

            async def call(name: str, limiter: appinfra.rate_limit.RateLimiter) -> None:
                await limiter.anext()
                ended.append((name, clock.monotonic()))

            slow, fast = (
                appinfra.rate_limit.RateLimiter(Mock(), per_minute)
                for per_minute in (20, 60)
            )
            await asyncio.wait_for(
                asyncio.gather(
                    call("slow", slow), call("fast", fast), call("fast", fast)
                ),
                60.0,
            )
            return ended

        with FakeClock() as clock:
            ended = asyncio.run(run())
        assert ended == [("fast", 1001.0), ("fast", 1002.0), ("slow", 1003.0)]

    def test_decorator(self, target):
        @FakeClock(modules=[_MODULE])
        def wait_ten_seconds() -> float:
            target.time.sleep(10.0)
            return target.time.monotonic()

        assert wait_ten_seconds() == 1010.0
        assert target.time is time

    def test_decorator_starts_each_call_on_a_fresh_clock(self, target):
        @FakeClock(modules=[_MODULE])
        def wait_ten_seconds() -> float:
            target.time.sleep(10.0)
            return target.time.monotonic()

        assert wait_ten_seconds() == 1010.0
        assert wait_ten_seconds() == 1010.0

    def test_decorator_passes_arguments_and_keeps_the_name(self, target):
        @FakeClock(start=0.0, modules=[_MODULE])
        def wait(secs: float, *, times: int) -> float:
            for _ in range(times):
                target.time.sleep(secs)
            return target.time.monotonic()

        assert wait(2.0, times=3) == 6.0
        assert wait.__name__ == "wait"

    @FakeClock(modules=[_MODULE])
    def test_decorated_test_still_takes_fixtures(self, target):
        target.time.sleep(10.0)
        assert target.time.monotonic() == 1010.0

    def test_decorator_rejects_async_and_generator_functions(self):
        """Their call only makes a coroutine or generator: the body would run after the clock."""

        async def coroutine() -> None:
            pass

        def generator():
            yield

        async def async_generator():
            yield

        # A partial has no __qualname__ for the message, and still gets the TypeError
        for func in (
            coroutine,
            generator,
            async_generator,
            functools.partial(coroutine),
            functools.partial(generator),
        ):
            with pytest.raises(TypeError, match="with FakeClock"):
                FakeClock()(func)

    def test_decorator_error_names_a_partial_without_its_arguments(self):
        """A partial's bound arguments, a credential say, stay out of the message."""

        async def coroutine(token: str) -> None:
            pass

        wrapped = functools.partial(functools.partial(coroutine, token="s3cr3t"))
        with pytest.raises(TypeError) as excinfo:
            FakeClock()(wrapped)
        assert "coroutine" in str(excinfo.value)
        assert "s3cr3t" not in str(excinfo.value)


@pytest.fixture
def plugin_fake_clock(request: pytest.FixtureRequest, fake_clock):
    """The plugin's fake_clock fixture; --real-clock replaces it, so its tests skip there."""
    if request.config.getoption("--real-clock"):
        pytest.skip("--real-clock replaces the fake_clock fixture these tests check")
    return fake_clock


class TestFixture:
    """The fake_clock fixture: appinfra's modules on the clock, plus any the test patches."""

    def test_appinfra_modules_on_the_clock(self, plugin_fake_clock):
        appinfra.rate_limit.time.sleep(1.0)
        assert plugin_fake_clock.monotonic() == 1001.0

    def test_patch_a_project_module(self, plugin_fake_clock, target):
        plugin_fake_clock.patch(_MODULE)
        target.time.sleep(2.0)
        assert plugin_fake_clock.monotonic() == 1002.0
