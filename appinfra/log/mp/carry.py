# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Logger carried to a runtime process task's child, and the records the
child logs handed to the parent's handlers. Internal: the runtime's."""

from __future__ import annotations

import logging
from typing import Any

from ..callback import CallbackRegistry
from ..config import LogConfig
from ..level_manager import LogLevelManager
from ..logger import Logger
from .queue_handler import MPQueueHandler, Sink


def carried(lg: Logger) -> dict[str, Any]:
    """What a child needs to log as *lg* does, picklable: the lowest level
    *lg* lets through, its name, the LogLevelManager rules and its extra
    fields. A value in extra that does not pickle fails the child's start."""
    return {
        # A child's logger has no ancestors: it gets the lowest level *lg*
        # lets through, its ancestors and a disable included
        "level": lg._lowest_enabled_level(),
        "name": lg.name,
        "level_rules": LogLevelManager.get_instance().to_dict(),
        "extra": lg._extra.copy(),
    }


def rebuilt(config: dict[str, Any], name: str, sink: Sink) -> Logger:
    """In the child: Logger *name* as carried() gave *config*, its records
    prepared for pickling and put on *sink*. Its level is the carried one for
    the carried logger's own name, else a LogLevelManager rule matching
    *name*, else the carried one.

    Raises:
        ReservedKeyError: If an extra key collides with a LogRecord attribute.
    """
    level_manager = LogLevelManager.get_instance()
    level_manager.from_dict(config["level_rules"])
    # The carried logger's own rule is already in its carried level; applying
    # it again would lift the child above the parent's ancestors
    level: int | str | None = None
    if name != config["name"]:
        level = level_manager.get_effective_level(name)
    if level is None:
        level = config["level"]
    if isinstance(level, str):
        level = getattr(logging, level.upper(), logging.INFO)
    lg = Logger(name, LogConfig.from_params(level=level), CallbackRegistry())
    lg.setLevel(level)
    handler = MPQueueHandler(sink)
    handler.setLevel(level)
    lg.addHandler(handler)
    lg.propagate = False
    if config["extra"]:
        lg.set_extra(config["extra"])
    return lg


def handle_record(lg: Logger, record: logging.LogRecord) -> None:
    """Dispatch *record*, logged in another process, to *lg*'s handlers: not
    lg.handle(), as the other process filtered it by level already. A view
    logger's are its root's. A handler above the record's level skips it; one
    that fails reports it itself (handleError()), and the others still get
    the record."""
    root = getattr(lg, "_root_logger", None)
    handlers = list(root.handlers if root is not None else lg.handlers)
    for handler in handlers:
        if record.levelno < handler.level:
            continue
        try:
            handler.handle(record)
        except Exception:
            handler.handleError(record)
