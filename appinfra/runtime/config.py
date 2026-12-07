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
    """How a runtime's process tasks start and log.

    Attributes:
        method: The multiprocessing start method of each child.
        logs: Where the children's log records are handled: "thread", on a
            thread of the runtime's own, or "rt-io" (see relay.py).
        task_ids: How many task ids a child takes from the root runtime at
            a time, for the tasks it spawns.
    """

    method: str = "forkserver"
    logs: str = "thread"
    task_ids: int = 1024

    def __post_init__(self) -> None:
        """Validate the fields; ValueError if any is invalid."""
        if self.method == "fork":
            raise ValueError(
                "method 'fork' is not supported: a running runtime has threads, "
                "and a forked child can deadlock on a lock one of them held"
            )
        if self.method not in METHODS:
            raise ValueError(f"method must be one of {METHODS}, not {self.method!r}")
        if self.logs not in LOGS:
            raise ValueError(f"logs must be one of {LOGS}, not {self.logs!r}")
        if type(self.task_ids) is not int or self.task_ids < 1:
            raise ValueError(f"task_ids must be a positive int, not {self.task_ids!r}")


@dataclass(frozen=True)
class Config:
    """What a runtime is configured with; every field has a default.

    Attributes:
        process: How its process tasks start and log.
        stop_timeout: Seconds shutdown() and flush() wait for the tasks when
            called without a timeout.
        kill_timeout: Seconds a task has to end after its hard stop, before
            it is lost; a task on a thread is lost at once.
    """

    process: ProcessConfig = field(default_factory=ProcessConfig)
    stop_timeout: float = 5.0
    kill_timeout: float = 1.0

    def __post_init__(self) -> None:
        """Validate the timeouts; ValueError if one is invalid."""
        _check_positive("stop_timeout", self.stop_timeout)
        if isinstance(self.kill_timeout, bool) or not 0 <= self.kill_timeout < math.inf:
            raise ValueError(
                "kill_timeout must be a finite number of seconds, 0 or more, "
                f"not {self.kill_timeout!r}"
            )

    @classmethod
    def from_config(cls, section: Mapping[str, Any]) -> Config:
        """The config a section gives, a key left out keeping its default.

        A timeout is seconds, or a duration string such as "500ms" or "1m30s".

        Raises:
            ValueError: If a key is unknown, or a value invalid.
        """
        _check_keys("runtime", section, {f.name for f in fields(cls)})
        process = section.get("process") or {}
        _check_keys("runtime process", process, {f.name for f in fields(ProcessConfig)})
        timeouts = {
            name: _seconds(name, section[name])
            for name in ("stop_timeout", "kill_timeout")
            if name in section
        }
        return cls(process=ProcessConfig(**process), **timeouts)


def _check_positive(name: str, value: float) -> None:
    """Raise ValueError unless *value* is a positive, finite number."""
    if isinstance(value, bool) or not 0 < value < math.inf:
        raise ValueError(
            f"{name} must be a positive, finite number of seconds, not {value!r}"
        )


def _check_keys(where: str, section: Mapping[str, Any], known: set[str]) -> None:
    """Raise ValueError for a key of *section* outside *known*."""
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
