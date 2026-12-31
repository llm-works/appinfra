# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Tests for scheduler functionality.

Tests key scheduler features including:
- Period enum and exception classes
- Helper functions for validation and parsing
- Sched initialization and setup
- Period-specific scheduling (daily, weekly, monthly, hourly, minutely)
- Synchronization and triggering
- Generator-based execution
- Status monitoring and control
"""

import contextlib
import datetime
import itertools
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from appinfra.runtime import StopSignal
from appinfra.stop import StopEvent
from appinfra.time import sched as sched_module
from appinfra.time.sched import (
    SECONDS_PER_DAY,
    SECONDS_PER_HOUR,
    SECONDS_PER_MINUTE,
    SECONDS_PER_WEEK,
    InvalidConfigError,
    InvalidTimeFormatError,
    Period,
    Sched,
    SchedulerError,
    UnsupportedPeriodError,
    _normalize_period,
    _parse_hhmm_format,
    _parse_offset,
    _validate_logger,
    _validate_weekday,
)

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def mock_logger():
    """Create mock logger with LoggerFactory patching."""
    logger = Mock()
    logger.info = Mock()
    logger.debug = Mock()
    logger.error = Mock()
    logger.name = "test"

    # Patch LoggerFactory.derive to return a logger mock
    with patch("appinfra.time.sched.LoggerFactory") as mock_factory:
        derived_logger = Mock()
        derived_logger.info = Mock()
        derived_logger.debug = Mock()
        derived_logger.error = Mock()
        mock_factory.derive.return_value = derived_logger
        yield logger


# =============================================================================
# Test Period Enum
# =============================================================================


class TestPeriodEnum:
    """Test Period enum."""

    def test_period_values(self):
        """Test Period enum values."""
        assert Period.DAILY.value == "daily"
        assert Period.WEEKLY.value == "weekly"
        assert Period.MONTHLY.value == "monthly"
        assert Period.HOURLY.value == "hourly"
        assert Period.MINUTELY.value == "minutely"

    def test_period_comparison(self):
        """Test Period enum comparison."""
        assert Period.DAILY == Period.DAILY
        assert Period.DAILY != Period.WEEKLY


# =============================================================================
# Test Exception Classes
# =============================================================================


class TestExceptionClasses:
    """Test exception hierarchy."""

    def test_scheduler_error_is_exception(self):
        """Test SchedulerError inherits from Exception."""
        error = SchedulerError("test")
        assert isinstance(error, Exception)

    def test_unsupported_period_error(self):
        """Test UnsupportedPeriodError."""
        error = UnsupportedPeriodError("Invalid period")
        assert isinstance(error, SchedulerError)

    def test_invalid_time_format_error(self):
        """Test InvalidTimeFormatError."""
        error = InvalidTimeFormatError("Invalid time")
        assert isinstance(error, SchedulerError)

    def test_invalid_configuration_error(self):
        """Test InvalidConfigError."""
        error = InvalidConfigError("Invalid config")
        assert isinstance(error, SchedulerError)


# =============================================================================
# Test Helper Functions
# =============================================================================


class TestHelperFunctions:
    """Test module-level helper functions."""

    def test_validate_logger_with_valid_logger(self):
        """Test _validate_logger with valid logger."""
        logger = Mock()
        # Should not raise
        _validate_logger(logger)

    def test_validate_logger_with_none_raises_error(self):
        """Test _validate_logger with None raises error."""
        with pytest.raises(InvalidConfigError, match="Logger cannot be None"):
            _validate_logger(None)

    def test_normalize_period_with_enum(self):
        """Test _normalize_period with Period enum."""
        result = _normalize_period(Period.DAILY)
        assert result == Period.DAILY

    def test_normalize_period_with_string(self):
        """Test _normalize_period with string."""
        result = _normalize_period("daily")
        assert result == Period.DAILY

    def test_normalize_period_with_uppercase_string(self):
        """Test _normalize_period handles case insensitivity."""
        result = _normalize_period("DAILY")
        assert result == Period.DAILY

    def test_normalize_period_with_invalid_string(self):
        """Test _normalize_period with invalid string raises error."""
        with pytest.raises(UnsupportedPeriodError, match="Unsupported period"):
            _normalize_period("invalid")

    def test_validate_weekday_for_weekly_period(self):
        """Test _validate_weekday validates for weekly scheduling."""
        result = _validate_weekday(Period.WEEKLY, 3)
        assert result == 3

    def test_validate_weekday_for_weekly_without_weekday_raises_error(self):
        """Test _validate_weekday raises error when weekday missing."""
        with pytest.raises(InvalidConfigError, match="weekday must be specified"):
            _validate_weekday(Period.WEEKLY, None)

    def test_validate_weekday_out_of_range_raises_error(self):
        """Test _validate_weekday validates range."""
        with pytest.raises(InvalidConfigError, match="weekday must be between 0"):
            _validate_weekday(Period.WEEKLY, 7)

    def test_validate_weekday_for_non_weekly_period(self):
        """Test _validate_weekday returns None for non-weekly periods."""
        result = _validate_weekday(Period.DAILY, None)
        assert result is None

    def test_parse_offset_valid_hourly(self):
        """Test _parse_offset with valid hourly offset."""
        hour, minute = _parse_offset("15", Period.HOURLY)
        assert hour == 0
        assert minute == 15

    def test_parse_offset_valid_minutely(self):
        """Test _parse_offset with valid minutely offset."""
        hour, second = _parse_offset("30", Period.MINUTELY)
        assert hour == 0
        assert second == 30

    def test_parse_offset_out_of_range_raises_error(self):
        """Test _parse_offset validates range."""
        with pytest.raises(InvalidTimeFormatError, match="offset must be between"):
            _parse_offset("70", Period.HOURLY)

    def test_parse_offset_invalid_format_raises_error(self):
        """Test _parse_offset with invalid format."""
        with pytest.raises(InvalidTimeFormatError, match="Invalid offset format"):
            _parse_offset("abc", Period.HOURLY)

    def test_parse_hhmm_format_valid(self):
        """Test _parse_hhmm_format with valid time."""
        hour, minute = _parse_hhmm_format("14:30")
        assert hour == 14
        assert minute == 30

    def test_parse_hhmm_format_single_digit_hour(self):
        """Test _parse_hhmm_format with single digit hour."""
        hour, minute = _parse_hhmm_format("9:30")
        assert hour == 9
        assert minute == 30

    def test_parse_hhmm_format_invalid_hour_raises_error(self):
        """Test _parse_hhmm_format validates hour range."""
        with pytest.raises(InvalidTimeFormatError, match="Hour must be between"):
            _parse_hhmm_format("25:30")

    def test_parse_hhmm_format_invalid_minute_raises_error(self):
        """Test _parse_hhmm_format validates minute range."""
        with pytest.raises(InvalidTimeFormatError, match="Minute must be between"):
            _parse_hhmm_format("14:70")

    def test_parse_hhmm_format_unsupported_format_raises_error(self):
        """Test _parse_hhmm_format with unsupported format."""
        with pytest.raises(InvalidTimeFormatError, match="Unsupported time format"):
            _parse_hhmm_format("14")


# =============================================================================
# Test Sched Initialization
# =============================================================================


class TestSchedInitialization:
    """Test Sched initialization."""

    def test_init_with_valid_daily_schedule(self, mock_logger):
        """Test initialization with daily schedule."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        assert sched.period == Period.DAILY
        assert sched._hour == 14
        assert sched._minute == 30
        assert sched.is_running is False

    def test_init_with_weekly_schedule(self, mock_logger):
        """Test initialization with weekly schedule."""
        sched = Sched(mock_logger, Period.WEEKLY, "09:00", weekday=0)
        assert sched.period == Period.WEEKLY
        assert sched._weekday == 0

    def test_init_with_hourly_schedule(self, mock_logger):
        """Test initialization with hourly schedule."""
        sched = Sched(mock_logger, Period.HOURLY, "15")
        assert sched.period == Period.HOURLY
        assert sched._minute == 15

    def test_init_with_minutely_schedule(self, mock_logger):
        """Test initialization with minutely schedule."""
        sched = Sched(mock_logger, Period.MINUTELY, "30")
        assert sched.period == Period.MINUTELY
        assert sched._minute == 30

    def test_init_with_none_logger_raises_error(self):
        """Test initialization with None logger raises error."""
        with pytest.raises(InvalidConfigError):
            Sched(None, Period.DAILY, "14:30")

    def test_init_with_string_period(self, mock_logger):
        """Test initialization with string period."""
        sched = Sched(mock_logger, "daily", "14:30")
        assert sched.period == Period.DAILY

    def test_init_with_custom_sleep_interval(self, mock_logger):
        """Test initialization with custom sleep interval."""
        sched = Sched(mock_logger, Period.DAILY, "14:30", sleep_interval=5)
        assert sched._sleep_interval == 5


# =============================================================================
# Test Sched Properties
# =============================================================================


class TestSchedProperties:
    """Test Sched properties."""

    def test_period_property(self, mock_logger):
        """Test period property."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        assert sched.period == Period.DAILY

    def test_next_t_property_getter(self, mock_logger):
        """Test next_t property getter."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        assert sched.next_t is None

    def test_next_t_property_setter(self, mock_logger):
        """Test next_t property setter."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        sched.next_t = 1234567890.0
        assert sched.next_t == 1234567890.0

    def test_lg_property(self, mock_logger):
        """Test lg property."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        assert sched.lg is not None

    def test_is_running_property(self, mock_logger):
        """Test is_running property."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        assert sched.is_running is False


# =============================================================================
# Test Sched Setup Methods
# =============================================================================


class TestSchedSetup:
    """Test Sched setup methods."""

    @pytest.mark.parametrize(
        ("period", "when", "at"),
        [
            (Period.DAILY, "14:30", (2026, 5, 25, 14, 30)),
            (Period.HOURLY, "45", (2026, 5, 25, 14, 45)),
            (Period.MINUTELY, "45", (2026, 5, 25, 14, 30, 45)),
        ],
    )
    def test_setup_sets_a_later_next_time(self, mock_logger, clock, period, when, at):
        clock.t = _ts(*at)  # exactly on the schedule's own time
        sched = Sched(mock_logger, period, when)
        sched._setup(clock.t)
        assert sched.next_t is not None and sched.next_t > clock.t

    def test_setup_daily_advances_when_time_passed(self, mock_logger, clock):
        clock.t = _ts(2026, 5, 25, 23, 59)
        sched = Sched(mock_logger, Period.DAILY, "08:00")
        sched._setup(clock.t)
        assert sched.next_t == _ts(2026, 5, 26, 8, 0)

    def test_setup_weekly_advances_when_same_weekday_time_passed(
        self, mock_logger, clock
    ):
        clock.t = _ts(2026, 5, 25, 14, 0)  # Monday afternoon
        sched = Sched(mock_logger, Period.WEEKLY, "08:00", weekday=0)
        sched._setup(clock.t)
        assert sched.next_t == _ts(2026, 6, 1, 8, 0)  # next Monday 08:00

    def test_setup_weekly_fires_today_when_same_weekday_time_not_passed(
        self, mock_logger, clock
    ):
        clock.t = _ts(2026, 5, 25, 6, 0)  # Monday morning
        sched = Sched(mock_logger, Period.WEEKLY, "08:00", weekday=0)
        sched._setup(clock.t)
        assert sched.next_t == _ts(2026, 5, 25, 8, 0)  # same Monday 08:00

    def test_setup_minutely_advances_when_time_passed(self, mock_logger, clock):
        clock.t = _ts(2026, 5, 25, 12, 0, 30)
        sched = Sched(mock_logger, Period.MINUTELY, "5")
        sched._setup(clock.t)
        assert sched.next_t == _ts(2026, 5, 25, 12, 1, 5)

    def test_log_scheduler_status_emits_debug(self, mock_logger):
        """Cover _log_scheduler_status (debug log emission)."""
        sched = Sched(mock_logger, Period.DAILY, "09:00")
        sched._next_t = time.time() + 3600
        sched._log_scheduler_status(delay=3600.0)
        sched.lg.debug.assert_called_once()


# =============================================================================
# Test Sched Sync
# =============================================================================


class TestSchedSync:
    """Test Sched sync method."""

    def test_sync_first_call_sets_up_next_time(self, mock_logger):
        """Test sync() sets up next time on first call."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        assert sched.next_t is None

        triggered, delay = sched.sync()
        assert sched.next_t is not None
        assert triggered is False

    def test_sync_with_instant_triggers_immediately(self, mock_logger):
        """Test sync(instant=True) triggers on first call."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")

        triggered, delay = sched.sync(instant=True)
        assert triggered is True

    def test_sync_returns_false_before_scheduled_time(self, mock_logger):
        """Test sync() returns False before scheduled time."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        sched.next_t = time.time() + 3600  # 1 hour in future

        triggered, delay = sched.sync()
        assert triggered is False
        assert delay > 0

    def test_sync_returns_true_after_scheduled_time(self, mock_logger):
        """Test sync() returns True after scheduled time."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        sched.next_t = time.time() - 1  # 1 second in past

        triggered, delay = sched.sync()
        assert triggered is True


# =============================================================================
# Test Sched Schedule Next
# =============================================================================


class TestSchedNextRun:
    """After a run, the next one is a period later."""

    @pytest.mark.parametrize(
        ("period", "when", "weekday", "step"),
        [
            (Period.DAILY, "14:30", None, SECONDS_PER_DAY),
            (Period.WEEKLY, "14:30", 2, SECONDS_PER_WEEK),
            (Period.HOURLY, "15", None, SECONDS_PER_HOUR),
            (Period.MINUTELY, "30", None, SECONDS_PER_MINUTE),
        ],
    )
    def test_next_run_is_one_period_later(
        self, mock_logger, clock, period, when, weekday, step
    ):
        clock.t = _ts(2026, 6, 1, 12, 0)  # no DST change within a week
        sched = Sched(mock_logger, period, when, weekday=weekday)
        sched.sync()
        first = sched.next_t
        assert _fire(sched, clock) == first + step


# =============================================================================
# Test Sched Run
# =============================================================================


class TestSchedRun:
    """Test Sched run method."""

    def test_run_sets_running_flag(self, mock_logger):
        """Test run() sets running flag when generator starts."""
        sched = Sched(mock_logger, Period.MINUTELY, "30", sleep_interval=0.01)
        sched.next_t = time.time() - 1  # Past time to trigger immediately

        # Initially not running
        assert sched.is_running is False

        gen = sched.run()

        # Get first yield to start generator
        timestamp = next(gen)
        assert isinstance(timestamp, float)

        # Stop and cleanup
        sched.stop()
        with contextlib.suppress(StopIteration):
            next(gen)

    def test_run_yields_timestamps(self, mock_logger):
        """Test run() yields timestamps when triggered."""
        sched = Sched(mock_logger, Period.MINUTELY, "30", sleep_interval=0.01)
        sched.next_t = time.time() - 1  # Past time

        gen = sched.run()
        timestamp = next(gen)

        assert isinstance(timestamp, float)
        assert timestamp > 0

        sched.stop()
        with contextlib.suppress(StopIteration):
            next(gen)

    @pytest.mark.parametrize("make", [StopEvent, StopSignal])
    def test_a_stop_given_ends_the_loop(self, mock_logger, make):
        """Test run() ends with the stop, not a sleep_interval later."""
        stop, triggered = make(), []
        sched = Sched(mock_logger, Period.MINUTELY, "30", sleep_interval=3600)
        sched.next_t = time.time() - 1  # Past time to trigger immediately

        for timestamp in sched.run(stop=stop):
            triggered.append(timestamp)
            stop.set()

        assert len(triggered) == 1
        assert sched.is_running is False

    @pytest.mark.parametrize("make", [StopEvent, StopSignal])
    def test_a_stop_already_set_runs_nothing(self, mock_logger, make):
        """Test run() does not trigger once stopped, though a run is due."""
        stop = make()
        stop.set()
        sched = Sched(mock_logger, Period.MINUTELY, "30", sleep_interval=3600)
        sched.next_t = time.time() - 1  # Past time to trigger immediately

        assert list(sched.run(stop=stop)) == []
        assert sched.is_running is False


# =============================================================================
# Test Sched Control Methods
# =============================================================================


class TestSchedControl:
    """Test Sched control methods."""

    def test_stop_sets_running_false(self, mock_logger):
        """Test stop() sets running flag to False."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        sched._running = True

        sched.stop()
        assert sched.is_running is False

    def test_get_status_returns_dict(self, mock_logger):
        """Test get_status() returns dict."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        status = sched.get_status()

        assert isinstance(status, dict)
        assert "period" in status
        assert "next_execution" in status
        assert "is_running" in status

    def test_get_status_includes_weekday_for_weekly(self, mock_logger):
        """Test get_status() includes weekday for weekly period."""
        sched = Sched(mock_logger, Period.WEEKLY, "09:00", weekday=0)
        status = sched.get_status()

        assert status["weekday"] == 0

    def test_get_status_weekday_none_for_daily(self, mock_logger):
        """Test get_status() has None weekday for non-weekly periods."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        status = sched.get_status()

        assert status["weekday"] is None


# =============================================================================
# Test Context Manager
# =============================================================================


class TestContextManager:
    """Test Sched context manager."""

    def test_context_manager_enter(self, mock_logger):
        """Test __enter__ returns self."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        with sched as s:
            assert s is sched

    def test_context_manager_exit_calls_stop(self, mock_logger):
        """Test __exit__ calls stop()."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        sched._running = True

        with sched:
            pass

        assert sched.is_running is False


# =============================================================================
# Test Repr
# =============================================================================


class TestRepr:
    """Test Sched __repr__."""

    def test_repr_includes_key_info(self, mock_logger):
        """Test __repr__ includes key information."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        repr_str = repr(sched)

        assert "Sched" in repr_str
        assert "daily" in repr_str
        assert "14:30" in repr_str


# =============================================================================
# Test Integration Scenarios
# =============================================================================


class TestIntegrationScenarios:
    """Test real-world scheduler scenarios."""

    def test_daily_scheduler_workflow(self, mock_logger):
        """Test complete daily scheduler workflow."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")

        # Check initial state
        assert sched.is_running is False
        assert sched.next_t is None

        # Sync to set up
        triggered, delay = sched.sync()
        assert sched.next_t is not None
        assert triggered is False

        # Get status
        status = sched.get_status()
        assert status["period"] == "daily"

    def test_scheduler_with_instant_trigger(self, mock_logger):
        """Test scheduler with instant trigger."""
        sched = Sched(mock_logger, Period.HOURLY, "15", sleep_interval=0.01)

        gen = sched.run(instant=True)
        timestamp = next(gen)

        assert timestamp > 0

        sched.stop()
        with contextlib.suppress(StopIteration):
            next(gen)


# =============================================================================
# Test Edge Cases
# =============================================================================


class TestEdgeCases:
    """Test edge cases and boundary conditions."""

    def test_sched_with_midnight_time(self, mock_logger):
        """Test scheduler with midnight time."""
        sched = Sched(mock_logger, Period.DAILY, "00:00")
        assert sched._hour == 0
        assert sched._minute == 0

    def test_sched_with_23_59_time(self, mock_logger):
        """Test scheduler with 23:59 time."""
        sched = Sched(mock_logger, Period.DAILY, "23:59")
        assert sched._hour == 23
        assert sched._minute == 59

    def test_sched_with_zero_offset_hourly(self, mock_logger):
        """Test scheduler with zero offset for hourly."""
        sched = Sched(mock_logger, Period.HOURLY, "0")
        assert sched._minute == 0

    def test_next_t_can_be_set_to_none(self, mock_logger):
        """Test next_t property can be set to None."""
        sched = Sched(mock_logger, Period.DAILY, "14:30")
        sched.next_t = 1000.0
        sched.next_t = None
        assert sched.next_t is None


# =============================================================================
# Test Weekly and Monthly Scheduling
# =============================================================================


class TestWeeklyScheduling:
    """Test weekly scheduling functionality."""

    def test_weekly_scheduling_initialization(self, mock_logger):
        """Test weekly scheduler initialization."""
        # Create scheduler for Wednesday (weekday=2) at 14:30
        sched = Sched(mock_logger, Period.WEEKLY, "14:30", weekday=2)

        assert sched.period == Period.WEEKLY
        assert sched._weekday == 2  # Wednesday
        assert sched._hour == 14
        assert sched._minute == 30

    def test_weekly_scheduling_all_weekdays(self, mock_logger):
        """Test weekly scheduling for all weekdays."""
        # Test for each day of the week (0=Monday, 6=Sunday)
        for weekday_num in range(7):
            sched = Sched(mock_logger, Period.WEEKLY, "12:00", weekday=weekday_num)
            assert sched._weekday == weekday_num
            assert sched._hour == 12
            assert sched._minute == 0


class TestMonthlyScheduling:
    """Test monthly scheduling functionality."""

    def test_monthly_scheduling_initialization(self, mock_logger):
        """Test monthly scheduler initialization."""
        sched = Sched(mock_logger, Period.MONTHLY, "14:30")

        assert sched.period == Period.MONTHLY
        assert sched._hour == 14
        assert sched._minute == 30

    def test_monthly_scheduling_midnight(self, mock_logger):
        """Test monthly scheduling at midnight."""
        sched = Sched(mock_logger, Period.MONTHLY, "00:00")

        assert sched._hour == 0
        assert sched._minute == 0


class TestCoverageImprovements:
    """Additional tests to improve coverage."""

    def test_invalid_time_format_error(self, mock_logger):
        """Test that invalid time format raises InvalidTimeFormatError (line 188)."""
        # Test completely invalid format (not matching any TIME_PATTERNS)
        with pytest.raises(InvalidTimeFormatError) as exc_info:
            Sched(mock_logger, Period.DAILY, "not:a:time:format")
        # Check that it's the right exception type (message can vary)
        assert isinstance(exc_info.value, InvalidTimeFormatError)

    def test_weekly_sync_triggers_setup(self, mock_logger):
        """Test weekly scheduler sync() triggers setup (lines 329, 357-371)."""
        sched = Sched(mock_logger, Period.WEEKLY, "14:30", weekday=3)  # Thursday

        # First sync() should call _setup_weekly
        result = sched.sync()

        # Should have set next_t
        assert sched.next_t is not None
        assert sched.next_t > 0

    def test_monthly_sync_triggers_setup(self, mock_logger):
        """Test monthly scheduler sync() triggers setup (lines 331, 397-412)."""
        sched = Sched(mock_logger, Period.MONTHLY, "14:30")

        # First sync() should call _setup_monthly
        result = sched.sync()

        # Should have set next_t
        assert sched.next_t is not None
        assert sched.next_t > 0

    def test_monthly_year_rollover(self, mock_logger, clock):
        clock.t = _ts(2025, 12, 15, 15, 0)
        sched = Sched(mock_logger, Period.MONTHLY, "14:30")
        sched._setup(clock.t)
        assert sched.next_t == _ts(2026, 1, 1, 14, 30)

    def test_hourly_time_already_passed(self, mock_logger, clock):
        clock.t = _ts(2030, 1, 1, 14, 45)
        sched = Sched(mock_logger, Period.HOURLY, "30")
        sched._setup(clock.t)
        assert sched.next_t == _ts(2030, 1, 1, 15, 30)

    def test_weekly_same_day_time_passed(self, mock_logger, clock):
        clock.t = _ts(2030, 1, 2, 15, 0)  # Wednesday, after 14:30
        sched = Sched(mock_logger, Period.WEEKLY, "14:30", weekday=2)
        sched._setup(clock.t)
        assert sched.next_t == _ts(2030, 1, 9, 14, 30)  # next Wednesday


# =============================================================================
# Daylight saving time and month lengths
# =============================================================================


class _Clock:
    """The time Sched reads, set by the test."""

    def __init__(self) -> None:
        self.t = 0.0


@contextlib.contextmanager
def _local_zone(zone: str) -> Iterator[None]:
    """The process's local zone is ``zone`` inside; on exit TZ is back to what it was (set or
    unset) before time.tzset() reloads it. Only TZ is restored: the test's own monkeypatch keeps
    its patches until its own teardown."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", zone)
        time.tzset()
        try:
            yield
        finally:
            mp.undo()
            time.tzset()


@pytest.fixture
def new_york() -> Iterator[None]:
    """Local time is America/New_York: fall-back 2026-11-01, spring-forward 2027-03-14."""
    with _local_zone("America/New_York"):
        yield


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Make Sched's time.time() read the returned clock's t."""
    c = _Clock()
    monkeypatch.setattr(
        sched_module, "time", SimpleNamespace(time=lambda: c.t, sleep=lambda _: None)
    )
    return c


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, new_york: None) -> _Clock:
    """Sched's time.time() reads clock.t; local time is America/New_York."""
    return _install_clock(monkeypatch)


@pytest.fixture
def utc_clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    """Sched's time.time() reads clock.t; local time is UTC."""
    with _local_zone("UTC"):
        yield _install_clock(monkeypatch)


def _ts(*wall: int, fold: int = 0) -> float:
    """Timestamp of a New York wall time; fold=1 is the second pass of the repeated hour."""
    return datetime.datetime(*wall, fold=fold).timestamp()  # type: ignore[misc]


def _fire(sched: Sched, clock: _Clock) -> float:
    """Move the clock to the next run, let it trigger, and return the run after it."""
    assert sched.next_t is not None
    clock.t = sched.next_t
    triggered, _ = sched.sync()
    assert triggered
    assert sched.next_t is not None
    return sched.next_t


class TestDaylightSaving:
    """Runs fall on the configured local time on both DST transition days."""

    def test_minutely_set_up_in_the_repeated_hour(self, mock_logger, clock):
        clock.t = _ts(2026, 11, 1, 1, 19, 50, fold=1)  # 01:19:50 EST, second pass
        sched = Sched(mock_logger, Period.MINUTELY, "45")
        sched.sync()
        assert sched.next_t == clock.t + 55  # 01:20:45 EST, not an hour earlier

    def test_minutely_fires_once_a_minute_through_fall_back(self, mock_logger, clock):
        clock.t = _ts(2026, 11, 1, 0, 59, 30)  # EDT
        sched = Sched(mock_logger, Period.MINUTELY, "0")
        sched.sync()
        runs = [_fire(sched, clock) for _ in range(150)]
        assert {b - a for a, b in itertools.pairwise(runs)} == {60}

    def test_hourly_keeps_the_second_pass_of_the_repeated_hour(
        self, mock_logger, clock
    ):
        clock.t = _ts(2026, 11, 1, 1, 40)  # 01:40 EDT, first pass
        sched = Sched(mock_logger, Period.HOURLY, "30")
        sched.sync()
        assert sched.next_t == _ts(2026, 11, 1, 1, 30, fold=1)  # 01:30 EST
        assert _fire(sched, clock) == _ts(2026, 11, 1, 2, 30)

    def test_daily_keeps_its_wall_time_across_fall_back(self, mock_logger, clock):
        clock.t = _ts(2026, 10, 31, 8, 0)  # EDT
        sched = Sched(mock_logger, Period.DAILY, "09:00")
        sched.sync()
        assert sched.next_t == _ts(2026, 10, 31, 9, 0)
        assert _fire(sched, clock) == _ts(2026, 11, 1, 9, 0)  # 09:00 EST, 25h later
        assert _fire(sched, clock) == _ts(2026, 11, 2, 9, 0)

    def test_daily_keeps_its_wall_time_across_spring_forward(self, mock_logger, clock):
        clock.t = _ts(2027, 3, 13, 8, 0)  # EST
        sched = Sched(mock_logger, Period.DAILY, "09:00")
        sched.sync()
        assert _fire(sched, clock) == _ts(2027, 3, 14, 9, 0)  # 09:00 EDT, 23h later

    def test_daily_in_the_repeated_hour_runs_once(self, mock_logger, clock):
        clock.t = _ts(2026, 11, 1, 1, 0)  # EDT
        sched = Sched(mock_logger, Period.DAILY, "01:30")
        sched.sync()
        assert sched.next_t == _ts(2026, 11, 1, 1, 30)  # first pass, EDT
        assert _fire(sched, clock) == _ts(2026, 11, 2, 1, 30)  # not again at 01:30 EST

    def test_daily_in_the_skipped_hour_runs_after_the_gap(self, mock_logger, clock):
        clock.t = _ts(2027, 3, 14, 0, 0)  # EST
        sched = Sched(mock_logger, Period.DAILY, "02:30")
        sched.sync()
        # 02:30 does not exist on that day; it runs one hour after 01:30 EST
        assert sched.next_t == _ts(2027, 3, 14, 1, 30) + 3600

    def test_weekly_keeps_its_wall_time_across_fall_back(self, mock_logger, clock):
        clock.t = _ts(2026, 10, 25, 8, 0)  # Sunday, EDT
        sched = Sched(mock_logger, Period.WEEKLY, "09:00", weekday=6)
        sched.sync()
        assert _fire(sched, clock) == _ts(2026, 11, 1, 9, 0)  # Sunday 09:00 EST


def _zoned(zone: str, *wall: int) -> float:
    """Timestamp of a wall time in ``zone``."""
    return datetime.datetime(*wall, tzinfo=ZoneInfo(zone)).timestamp()  # type: ignore[misc]


class TestTimezone:
    """Times are read in the given zone, DST included, whatever the process's local zone."""

    def test_daily_runs_at_the_zone_s_wall_time_across_fall_back(
        self, mock_logger, utc_clock
    ):
        ny = "America/New_York"
        utc_clock.t = _zoned(ny, 2026, 10, 31, 8, 0)
        sched = Sched(mock_logger, Period.DAILY, "11:00", tz=ny)
        sched.sync()
        assert sched.next_t == _zoned(ny, 2026, 10, 31, 11, 0)
        assert _fire(sched, utc_clock) == _zoned(ny, 2026, 11, 1, 11, 0)  # 25h later
        assert _fire(sched, utc_clock) == _zoned(ny, 2026, 11, 2, 11, 0)

    def test_daily_runs_at_the_zone_s_wall_time_across_spring_forward(
        self, mock_logger, utc_clock
    ):
        ny = "America/New_York"
        utc_clock.t = _zoned(ny, 2027, 3, 13, 8, 0)
        sched = Sched(mock_logger, Period.DAILY, "11:00", tz=ny)
        sched.sync()
        assert sched.next_t == _zoned(ny, 2027, 3, 13, 11, 0)
        assert _fire(sched, utc_clock) == _zoned(ny, 2027, 3, 14, 11, 0)  # 23h later

    def test_hourly_minute_is_the_zone_s(self, mock_logger, utc_clock):
        """Kolkata is UTC+05:30: its :00 is UTC's :30."""
        utc_clock.t = datetime.datetime(
            2030, 1, 1, 12, 10, tzinfo=datetime.UTC
        ).timestamp()
        sched = Sched(mock_logger, Period.HOURLY, "0", tz="Asia/Kolkata")
        sched.sync()
        assert (
            sched.next_t
            == datetime.datetime(2030, 1, 1, 12, 30, tzinfo=datetime.UTC).timestamp()
        )

    def test_weekly_day_is_the_zone_s(self, mock_logger, utc_clock):
        """Wednesday 02:00 UTC is still Tuesday evening in New York."""
        ny = "America/New_York"
        utc_clock.t = _zoned(ny, 2030, 1, 1, 21, 0)  # Tuesday 21:00 NY
        sched = Sched(mock_logger, Period.WEEKLY, "22:00", weekday=1, tz=ny)
        sched.sync()
        assert sched.next_t == _zoned(ny, 2030, 1, 1, 22, 0)

    def test_a_tzinfo_is_accepted(self, mock_logger, utc_clock):
        ny = ZoneInfo("America/New_York")
        utc_clock.t = _zoned("America/New_York", 2030, 1, 1, 8, 0)
        sched = Sched(mock_logger, Period.DAILY, "11:00", tz=ny)
        sched.sync()
        assert sched.next_t == _zoned("America/New_York", 2030, 1, 1, 11, 0)

    def test_status_shows_the_next_run_in_the_zone(self, mock_logger, utc_clock):
        ny = "America/New_York"
        utc_clock.t = _zoned(ny, 2030, 1, 1, 8, 0)
        sched = Sched(mock_logger, Period.DAILY, "11:00", tz=ny)
        sched.sync()
        status = sched.get_status()
        assert status["next_execution"] == "2030-01-01T11:00:00-05:00"
        assert status["tz"] == ny

    def test_a_zone_not_found_names_the_zone_database_as_a_cause(self, mock_logger):
        """A valid name fails the same way where no zone database is installed."""
        with pytest.raises(InvalidConfigError, match="unknown timezone.*tzdata"):
            Sched(mock_logger, Period.DAILY, "11:00", tz="Mars/Olympus_Mons")

    @pytest.mark.parametrize("tz", ["../etc/passwd", ""])
    def test_a_malformed_zone_name_is_invalid(self, mock_logger, tz):
        with pytest.raises(InvalidConfigError, match="^invalid timezone"):
            Sched(mock_logger, Period.DAILY, "11:00", tz=tz)


class TestMonthlyRuns:
    """Monthly runs land on the 1st of every month."""

    def test_monthly_runs_on_the_first(self, mock_logger, clock):
        clock.t = _ts(2026, 12, 15, 12, 0)
        sched = Sched(mock_logger, Period.MONTHLY, "09:00")
        sched.sync()
        runs = [sched.next_t] + [_fire(sched, clock) for _ in range(4)]
        assert runs == [
            _ts(2027, 1, 1, 9, 0),
            _ts(2027, 2, 1, 9, 0),
            _ts(2027, 3, 1, 9, 0),
            _ts(2027, 4, 1, 9, 0),  # after spring-forward, still 09:00
            _ts(2027, 5, 1, 9, 0),
        ]


class TestMissedRuns:
    """A scheduler that falls behind runs once, then waits for the next run."""

    def test_minutely_after_a_long_pause_runs_once(self, mock_logger, clock):
        clock.t = _ts(2026, 6, 1, 12, 0, 10)
        sched = Sched(mock_logger, Period.MINUTELY, "0")
        sched.sync()
        clock.t += 3 * 3600  # the machine slept
        assert sched.sync()[0] is True
        assert sched.sync()[0] is False
        assert sched.next_t == _ts(2026, 6, 1, 15, 1, 0)
