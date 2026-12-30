# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A logger carried to a process task's child, and its records handed back."""

from __future__ import annotations

import logging
import pickle
from collections.abc import Iterator
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from appinfra.log import (
    LogConfig,
    Logger,
    LoggerFactory,
    LogLevelManager,
    ReservedKeyError,
)
from appinfra.log.mp.carry import Carried, handle_record
from appinfra.log.mp.handler import SinkHandler


class Records:
    """A sink keeping what it is given."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []

    def put(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture(autouse=True)
def reset_level_manager() -> Iterator[None]:
    """A LogLevelManager of the test's own."""
    LogLevelManager.reset_instance()
    yield
    LogLevelManager.reset_instance()


def parent(level: str, name: str = "parent") -> Logger:
    """A root logger at *level*."""
    root = LoggerFactory.create_root(LogConfig.from_params(level=level))
    return LoggerFactory.derive(root, name)


def rule(pattern: str, level: str, priority: int = 1) -> None:
    LogLevelManager.get_instance().add_rule(
        pattern, level, source="test", priority=priority
    )


def in_child(carried: Carried) -> Logger:
    """*carried* rebuilt as a fresh child would: no rules of its own."""
    LogLevelManager.get_instance().clear_rules()
    return carried.rebuilt(Records())


class TestCarried:
    def test_it_carries_the_level_name_rules_and_extra(self) -> None:
        rule("/worker/*", "warning")
        lg = parent("debug")
        lg.set_extra({"service": "api"})
        carried = Carried.of(lg)
        assert (carried.level, carried.name) == (logging.DEBUG, lg.name)
        assert carried.extra == {"service": "api"}
        (carried_rule,) = carried.level_rules["rules"]
        assert (carried_rule["pattern"], carried_rule["level"]) == (
            "/worker/*",
            "warning",
        )

    def test_it_carries_the_default_level_of_the_rules(self) -> None:
        LogLevelManager.get_instance().set_default_level("error")
        assert Carried.of(parent("debug")).level_rules["default_level"] == "error"

    @pytest.mark.parametrize(
        ("case", "level"),
        [
            ("derived", logging.WARNING),
            ("under_a_louder_rule", logging.WARNING),
            ("under_a_disabled_logger", logging.CRITICAL + 1),
        ],
    )
    def test_it_carries_the_level_the_walk_lets_through(
        self, case: str, level: int
    ) -> None:
        """What isEnabledFor() lets through from the logger up, which a child
        with no ancestors to walk cannot find itself."""
        root = LoggerFactory.create_root(LogConfig.from_params(level="warning"))
        name = f"walk-{case}"
        if case == "under_a_louder_rule":
            rule(f"/{name}", "debug")
        lg = LoggerFactory.derive(root, name)
        if case != "derived":
            lg.disabled = case == "under_a_disabled_logger"
            lg = LoggerFactory.derive(lg, "b")
        assert Carried.of(lg).level == level

    def test_it_carries_a_global_logging_disable(self) -> None:
        """logging.disable() turns isEnabledFor() off; the child gets the same."""
        lg = parent("warning", "globally-disabled")
        logging.disable(logging.CRITICAL)
        try:
            assert Carried.of(lg).level == logging.CRITICAL + 1
        finally:
            logging.disable(logging.NOTSET)


class TestRebuilt:
    def test_it_is_rebuilt_from_a_pickled_copy(self) -> None:
        """As the child gets it: pickled with the process's arguments."""
        lg = parent("error")
        copy = pickle.loads(pickle.dumps(Carried.of(lg)))
        child = in_child(copy)
        assert (child.name, child.level) == (lg.name, logging.ERROR)

    def test_its_records_go_to_the_sink(self) -> None:
        sink = Records()
        lg = Carried.of(parent("info")).rebuilt(sink)
        lg.info("hello")
        assert not lg.propagate
        (handler,) = lg.handlers
        assert isinstance(handler, SinkHandler) and handler.sink is sink
        assert [r.getMessage() for r in sink.records] == ["hello"]

    def test_it_keeps_the_carried_level_under_its_own_rule(self) -> None:
        """A rule on the carried logger's own name is already in the carried
        level; the child does not apply it again above the parent's ancestors."""
        rule("/own-rule", "debug")
        child = in_child(Carried.of(parent("warning", "own-rule")))
        assert not child.isEnabledFor(logging.DEBUG)
        assert child.isEnabledFor(logging.WARNING)

    def test_it_restores_the_rules(self) -> None:
        """For the loggers derived from it in the child."""
        rule("/worker/*", "warning")
        in_child(Carried.of(parent("info")))
        manager = LogLevelManager.get_instance()
        assert manager.get_effective_level("/worker/a") == "warning"

    def test_it_applies_the_extra(self) -> None:
        lg = parent("info")
        lg.set_extra({"service": "api"})
        assert in_child(Carried.of(lg))._extra == {"service": "api"}

    def test_it_refuses_a_reserved_key(self) -> None:
        carried = replace(Carried.of(parent("info")), extra={"name": "x"})
        with pytest.raises(ReservedKeyError):
            in_child(carried)


def record(level: int = logging.INFO) -> logging.LogRecord:
    return logging.LogRecord("child", level, "/child.py", 1, "from a child", (), None)


def a_logger(*levels: int) -> MagicMock:
    """A logger with a handler at each of *levels*."""
    lg = MagicMock(spec=Logger)
    lg.handlers = [MagicMock(spec=logging.Handler, level=level) for level in levels]
    lg._root_logger = None
    return lg


class TestHandleRecord:
    def test_each_handler_gets_it(self) -> None:
        lg, rec = a_logger(logging.DEBUG, logging.INFO), record()
        handle_record(lg, rec)
        for handler in lg.handlers:
            handler.handle.assert_called_once_with(rec)

    def test_a_handler_above_its_level_skips_it(self) -> None:
        lg = a_logger(logging.WARNING)
        handle_record(lg, record(logging.INFO))
        lg.handlers[0].handle.assert_not_called()

    def test_one_below_the_loggers_level_by_now_is_dropped(self) -> None:
        """The child goes on logging from the level it started with."""
        lg = parent("info")
        root = lg._root_logger
        root.handlers = [MagicMock(spec=logging.Handler, level=logging.NOTSET)]

        root.setLevel(logging.WARNING)
        handle_record(lg, record(logging.INFO))
        handle_record(lg, passed := record(logging.WARNING))

        root.handlers[0].handle.assert_called_once_with(passed)

    def test_a_view_hands_it_to_its_roots_handlers(self) -> None:
        root, rec = a_logger(logging.DEBUG), record()
        view = a_logger()
        view._root_logger = root
        handle_record(view, rec)
        root.handlers[0].handle.assert_called_once_with(rec)

    def test_a_failing_handler_reports_it_and_the_rest_still_get_it(self) -> None:
        lg, rec = a_logger(logging.DEBUG, logging.DEBUG), record()
        lg.handlers[0].handle.side_effect = RuntimeError("handler failed")
        handle_record(lg, rec)
        lg.handlers[0].handleError.assert_called_once_with(rec)
        lg.handlers[1].handle.assert_called_once_with(rec)
