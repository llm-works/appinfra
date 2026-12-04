# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a runtime is configured with, in code or from a config section."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any

from ..time.delta import InvalidDurationError, delta_to_secs

# The start methods a process task's child may use. Not fork: a running
# runtime always has threads, and a forked child can inherit a lock one of
# them held
METHODS = ("forkserver", "spawn")

# Where the records a process task's child logs are handled in the parent: on
# a thread of the runtime's own, or on rt-io (runtime/relay.py)
LOGS = ("thread", "rt-io")


@dataclass(frozen=True)
class ProcessConfig:
    """How a runtime's process tasks start and are made to end.

    Attributes:
        method: The multiprocessing start method of each child: forkserver
            forks it from a server that imported the main module once, spawn
            starts a fresh interpreter that imports it again.
        grace: Seconds a child that outlived its stop gets after SIGTERM, and
            again after SIGKILL.
        logs: Where the records the children log are handled: "thread", on
            a thread of the runtime's own, started once one logs; "rt-io", on
            rt-io, which then waits for the logger's handlers, and every link
            with it.
        task_ids: How many task ids a child takes from the root runtime at
            a time, for the tasks it spawns: one request to the root per range.
    """

    method: str = "forkserver"
    grace: float = 2.0
    logs: str = "thread"
    task_ids: int = 1024

    def __post_init__(self) -> None:
        """Refuse a method the runtime cannot start children with, a grace
        that is not a positive number of seconds, unknown logs, and task_ids
        that are not a positive int.

        Raises:
            ValueError: If any is invalid.
        """
        if self.method == "fork":
            raise ValueError(
                "method 'fork' is not supported: a running runtime has threads, "
                "and a forked child can deadlock on a lock one of them held"
            )
        if self.method not in METHODS:
            raise ValueError(f"method must be one of {METHODS}, not {self.method!r}")
        _check_positive("grace", self.grace)
        if self.logs not in LOGS:
            raise ValueError(f"logs must be one of {LOGS}, not {self.logs!r}")
        if type(self.task_ids) is not int or self.task_ids < 1:
            raise ValueError(f"task_ids must be a positive int, not {self.task_ids!r}")


@dataclass(frozen=True)
class Config:
    """What a runtime is configured with; every field has a default.

    Attributes:
        process: How its process tasks start and are made to end.
        stop_timeout: Seconds shutdown() and flush() wait for the tasks when
            called without a timeout.
    """

    process: ProcessConfig = field(default_factory=ProcessConfig)
    stop_timeout: float = 5.0

    def __post_init__(self) -> None:
        """Refuse a stop_timeout that is not a positive number of seconds.

        Raises:
            ValueError: If it is not.
        """
        _check_positive("stop_timeout", self.stop_timeout)

    @classmethod
    def from_config(cls, section: Mapping[str, Any]) -> Config:
        """The config a section gives, a key left out keeping its default:
        process.method, process.grace, process.logs, process.task_ids and
        stop_timeout,
        durations as seconds or strings such as "500ms", "2s" or "1m30s".
        Every key the section accepts is passed on: none is checked and then
        left at its default.

        Raises:
            ValueError: If a key is unknown, or a value invalid.
        """
        _check_keys("runtime", section, {f.name for f in fields(cls)})
        process = section.get("process") or {}
        _check_keys("runtime process", process, {f.name for f in fields(ProcessConfig)})
        given: dict[str, Any] = {
            key: _seconds(key, value) if key == "grace" else value
            for key, value in process.items()
        }
        if "stop_timeout" not in section:
            return cls(process=ProcessConfig(**given))
        stop_timeout = _seconds("stop_timeout", section["stop_timeout"])
        return cls(process=ProcessConfig(**given), stop_timeout=stop_timeout)


def _check_positive(name: str, value: float) -> None:
    """Refuse *value*, the field *name*, unless it is a positive, finite
    number: a bool is not one, and nothing waits forever, as a wait that
    long overflows the platform's time."""
    if isinstance(value, bool) or not 0 < value < math.inf:
        raise ValueError(
            f"{name} must be a positive, finite number of seconds, not {value!r}"
        )


def _check_keys(where: str, section: Mapping[str, Any], known: set[str]) -> None:
    """Refuse a key of *section* outside *known*: a misspelt one would
    otherwise leave its default in place without a word."""
    unknown = sorted(set(section) - known)
    if unknown:
        raise ValueError(f"unknown {where} keys {unknown}; known: {sorted(known)}")


def _seconds(name: str, value: Any) -> float:
    """*value* in seconds: a number, or a duration string such as "2s"."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be seconds or a duration, not {value!r}")
    if isinstance(value, int | float):
        return float(value)
    try:
        return delta_to_secs(str(value))
    except InvalidDurationError as e:
        raise ValueError(f"{name} must be seconds or a duration, not {value!r}") from e


# The config of a runtime given none; frozen, so one instance serves every one
DEFAULT_CONFIG = Config()
