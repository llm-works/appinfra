# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
Which records a handler gets as its logger's level changes: those the logger
lets through, from the handler's own level up if it has one.
"""

import logging
from collections.abc import Callable, Iterator
from logging import DEBUG, ERROR, INFO, WARNING
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.app.core.logging_utils import setup_logging_from_config
from appinfra.dot_dict import DotDict
from appinfra.log import JSONLoggingBuilder, LogConfig, LoggerFactory, LoggingBuilder
from appinfra.log.builder.database import DatabaseHandlerConfig
from appinfra.log.level_manager import LogLevelManager
from appinfra.log.logger import Logger
from appinfra.log.reloader import ConfigReloader

NAME = "/handler-level"
TRACE = 5

Change = Callable[[Logger, str], object]


def reload(lg: Logger, level: str) -> None:
    ConfigReloader(lg)({"logging": {"level": level}})


def reconfigure(lg: Logger, level: str) -> None:
    LoggerFactory.reconfigure(lg.name, LogConfig.from_params(level))


def topic_rule(lg: Logger, level: str) -> None:
    manager = LogLevelManager.get_instance()
    manager.enable_runtime_updates()
    manager.add_rule(lg.name, level, source="api", priority=10)


def lowest(lg: Logger) -> list[int | None]:
    """The lowest level each of *lg*'s handlers gets a record of."""
    got: list[list[int]] = []
    for handler in lg.handlers:
        got.append([])
        handler.emit = lambda record, to=got[-1]: to.append(record.levelno)
    for level in (TRACE, DEBUG, INFO, WARNING, ERROR):
        lg.log(level, "a record")
    return [min(levels, default=None) for levels in got]


def clean() -> None:
    LogLevelManager.reset_instance()
    for name in (NAME, "/"):
        LoggerFactory.destroy_if_exists(name)


@pytest.fixture(autouse=True)
def _own_loggers_and_rules() -> Iterator[None]:
    clean()
    yield
    clean()


@pytest.mark.parametrize("change", [reload, reconfigure, topic_rule])
def test_a_handler_keeps_its_own_level(change: Change) -> None:
    """The logger's console handler has none."""
    lg = LoggerFactory.create(NAME, LogConfig.from_params("info"))
    lg.addHandler(logging.Handler(WARNING))

    seen = []
    for level in ("debug", "error", "info"):
        change(lg, level)
        seen.append(lowest(lg))

    assert seen == [[DEBUG, WARNING], [ERROR, ERROR], [INFO, WARNING]]


def test_a_level_equal_to_the_loggers_is_kept_too() -> None:
    lg = LoggerFactory.create(NAME, LogConfig.from_params("info"))
    lg.handlers[0].setLevel(INFO)

    reload(lg, "debug")

    assert lowest(lg) == [INFO]


@pytest.mark.parametrize(("level", "expected"), [(False, None), (True, INFO)])
def test_a_bool_is_off_or_info(level: bool, expected: int | None) -> None:
    builder = LoggingBuilder(NAME).with_level("debug").with_console_handler(level=level)

    assert lowest(builder.build()) == [expected]


def test_a_config_files_handlers_keep_their_levels() -> None:
    """Also one below the logger's, for when the logger's is lowered."""
    handlers: dict[str, Any] = {
        "none": {"type": "console"},
        "lower": {"type": "console", "level": "debug"},
        "higher": {"type": "console", "level": "error"},
        "off": {"type": "console", "level": False},
    }
    config = DotDict(logging={"level": "info", "handlers": handlers})
    lg, _ = setup_logging_from_config(config)

    seen = [lowest(lg)]
    for level in ("info", "trace", "warning"):
        reload(lg, level)
        seen.append(lowest(lg))

    assert seen == [
        [INFO, INFO, ERROR, None],
        [INFO, INFO, ERROR, None],
        [TRACE, DEBUG, ERROR, None],
        [WARNING, WARNING, ERROR, None],
    ]


def test_an_apps_default_handler_follows() -> None:
    lg, _ = setup_logging_from_config(DotDict(logging={"level": "info"}))
    assert lowest(lg) == [INFO]

    reload(lg, "debug")

    assert lowest(lg) == [DEBUG]


@pytest.mark.parametrize(
    "builder",
    [
        LoggingBuilder(NAME).with_console_handler(),
        LoggingBuilder(NAME).with_handler(DatabaseHandlerConfig("logs", MagicMock())),
        JSONLoggingBuilder(NAME),
        JSONLoggingBuilder(NAME).with_json_console(),
    ],
    ids=["console", "database", "json builder's console", "json console"],
)
def test_a_built_handler_without_a_level_follows(builder: LoggingBuilder) -> None:
    lg = builder.with_level("info").build()
    assert lowest(lg) == [INFO]

    reload(lg, "debug")

    assert lowest(lg) == [DEBUG]
