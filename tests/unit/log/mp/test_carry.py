# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A logger carried to a process task's child, and its records handed back."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from appinfra.log import (
    LogConfig,
    Logger,
    LoggerFactory,
    LogLevelManager,
    ReservedKeyError,
)
from appinfra.log.mp.carry import carried, handle_record, rebuilt
from appinfra.log.mp.queue_handler import MPQueueHandler


class Records:
    """A sink keeping what it is given."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []

    def put_nowait(self, record: logging.LogRecord) -> None:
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


def in_child(config: dict[str, object], name: str) -> Logger:
    """*config* rebuilt as a fresh child would: no rules of its own."""
    LogLevelManager.get_instance().clear_rules()
    return rebuilt(config, name, Records())


class TestCarried:
    def test_it_carries_the_level_name_rules_and_extra(self) -> None:
        rule("/worker/*", "warning")
        lg = parent("debug")
        lg.set_extra({"service": "api"})
        config = carried(lg)
        assert config["level"] == logging.DEBUG
        assert config["name"] == lg.name
        assert config["extra"] == {"service": "api"}
        (carried_rule,) = config["level_rules"]["rules"]
        assert (carried_rule["pattern"], carried_rule["level"]) == (
            "/worker/*",
            "warning",
        )

    def test_it_carries_the_default_level_of_the_rules(self) -> None:
        LogLevelManager.get_instance().set_default_level("error")
        assert carried(parent("debug"))["level_rules"]["default_level"] == "error"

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
        assert carried(lg)["level"] == level

    def test_it_carries_a_global_logging_disable(self) -> None:
        """logging.disable() turns isEnabledFor() off; the child gets the same."""
        lg = parent("warning", "globally-disabled")
        logging.disable(logging.CRITICAL)
        try:
            assert carried(lg)["level"] == logging.CRITICAL + 1
        finally:
            logging.disable(logging.NOTSET)


class TestRebuilt:
    def test_its_records_go_to_the_sink(self) -> None:
        sink = Records()
        lg = rebuilt(carried(parent("info")), "worker", sink)
        lg.info("hello")
        assert lg.name == "worker" and not lg.propagate
        (handler,) = lg.handlers
        assert isinstance(handler, MPQueueHandler) and handler.queue is sink
        assert [r.getMessage() for r in sink.records] == ["hello"]

    def test_it_logs_at_the_carried_level(self) -> None:
        assert in_child(carried(parent("error")), "worker").level == logging.ERROR

    def test_a_rule_matching_its_name_sets_its_level(self) -> None:
        rule("/worker/*", "warning")
        rule("/worker/verbose/*", "debug", priority=2)
        config = carried(parent("info"))
        assert in_child(config, "/worker/task1").level == logging.WARNING
        assert in_child(config, "/worker/verbose/task2").level == logging.DEBUG

    def test_with_no_rule_matching_it_keeps_the_carried_level(self) -> None:
        rule("/other/*", "warning")
        assert in_child(carried(parent("debug")), "/worker/a").level == logging.DEBUG

    def test_it_keeps_the_carried_level_under_its_own_rule(self) -> None:
        """A rule on the carried logger's own name is already in the carried
        level; the child does not apply it again above the parent's ancestors."""
        rule("/own-rule", "debug")
        lg = parent("warning", "own-rule")
        child = rebuilt(carried(lg), lg.name, Records())
        assert not child.isEnabledFor(logging.DEBUG)
        assert child.isEnabledFor(logging.WARNING)

    def test_it_applies_the_extra(self) -> None:
        lg = parent("info")
        lg.set_extra({"service": "api"})
        assert in_child(carried(lg), "worker")._extra == {"service": "api"}

    def test_it_refuses_a_reserved_key(self) -> None:
        config = {**carried(parent("info")), "extra": {"name": "x"}}
        with pytest.raises(ReservedKeyError):
            in_child(config, "worker")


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
