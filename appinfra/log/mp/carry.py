# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Logger carried to a runtime process task's child, and the records the
child logs handed to the parent's handlers. Internal: the runtime's."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from ..config import LogConfig
from ..level_manager import LogLevelManager
from ..logger import Logger
from .handler import Sink, SinkHandler


@dataclass(frozen=True)
class Carried:
    """What a child needs to log as a parent's logger does, picklable. A value
    in extra that does not pickle fails the child's start."""

    level: int  # the lowest level the logger lets through
    name: str
    level_rules: dict[str, Any]  # LogLevelManager.to_dict()
    extra: dict[str, Any]

    @classmethod
    def of(cls, lg: Logger) -> Carried:
        """*lg* as its child rebuilds it."""
        return cls(
            # A child's logger has no ancestors: it gets the lowest level *lg*
            # lets through, its ancestors and a disable included
            level=lg._lowest_enabled_level(),
            name=lg.name,
            level_rules=LogLevelManager.get_instance().to_dict(),
            extra=lg._extra.copy(),
        )

    def rebuilt(self, sink: Sink) -> Logger:
        """In the child: the carried logger at its carried level, its records
        prepared for pickling and put on *sink*. The LogLevelManager rules are
        restored for the loggers derived from it.

        Raises:
            ReservedKeyError: If an extra key collides with a LogRecord attribute.
        """
        LogLevelManager.get_instance().from_dict(self.level_rules)
        # Not the rule on its own name: that is already in the carried level,
        # and applying it again would lift the child above the parent's ancestors
        config = LogConfig.from_params(level=self.level)
        lg = Logger(self.name, config)
        lg.setLevel(self.level)
        handler = SinkHandler(sink)
        handler.setLevel(self.level)
        lg.addHandler(handler)
        lg.propagate = False
        if self.extra:
            lg.set_extra(self.extra)
        return lg


def handle_record(lg: Logger, record: logging.LogRecord) -> None:
    """Dispatch *record*, logged in another process, to *lg*'s handlers, if *lg*
    lets its level through. A view logger's are its root's. A handler above the
    record's level skips it; one that fails reports it itself (handleError()),
    and the others still get the record."""
    # The other process filtered by the level it started with
    if not lg.isEnabledFor(record.levelno):
        return
    root = getattr(lg, "_root_logger", None)
    handlers = list(root.handlers if root is not None else lg.handlers)
    for handler in handlers:
        if record.levelno < handler.level:
            continue
        try:
            handler.handle(record)
        except Exception:
            handler.handleError(record)
