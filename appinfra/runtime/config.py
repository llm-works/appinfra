# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a runtime is configured with, in code or from a config section."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Any

from ..time.delta import delta_to_secs
from .chan.wire import WIRES
from .core.cancel.timeout import ReducedTimeout, check_kill_timeout
from .core.task import Target

# The start methods a process task's child may use. Not fork: a running
# runtime always has threads, and a forked child can inherit a lock one of
# them held
METHODS = ("forkserver", "spawn")

# A section with no keys: what a key absent, or None, stands for
_NO_SECTION: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True)
class ProcessConfig:
    """How a runtime's process tasks start, and how far a child's logging may
    run ahead of the handlers.

    Attributes:
        method: The multiprocessing start method of each child.
        log_buffer: Bytes of records a child may have on their way to the
            handlers before its log calls wait: the buffer of its log socket,
            below 2 GiB, which the OS may round or cap.
        own_process_group: Each child leads a process group of its own, out
            of the terminal's: its Ctrl-C reaches the main process alone,
            whose stop reaches the children in order. False keeps them in the
            caller's group, for a program that handles the terminal's signals
            in its children.
        wire: How values, pickled, travel between the runtime's processes:
            "fixed_len" sends a fixed-length binary header and the value as it
            is; "pickle" pickles each again with its header, which is slower
            for large ones.
    """

    method: str = "forkserver"
    log_buffer: int = 256 << 10
    own_process_group: bool = True
    wire: str = "fixed_len"

    def __post_init__(self) -> None:
        """Validate the fields; ValueError if any is invalid."""
        if self.method == "fork":
            raise ValueError(
                "method 'fork' is not supported: a running runtime has threads, "
                "and a forked child can deadlock on a lock one of them held"
            )
        if self.method not in METHODS:
            raise ValueError(f"method must be one of {METHODS}, not {self.method!r}")
        log_buffer = self.log_buffer
        if isinstance(log_buffer, bool) or not isinstance(log_buffer, int):
            raise ValueError(f"log_buffer must be an int, not {log_buffer!r}")
        if not 0 < log_buffer < 1 << 31:  # a C int, as a socket option takes
            raise ValueError(
                f"log_buffer must be between 1 and {(1 << 31) - 1}, not {log_buffer}"
            )
        if not isinstance(self.own_process_group, bool):
            raise ValueError(
                f"own_process_group must be a bool, not {self.own_process_group!r}"
            )
        if self.wire not in (known := tuple(WIRES)):
            raise ValueError(f"wire must be one of {known}, not {self.wire!r}")


@dataclass(frozen=True)
class Config:
    """What a runtime is configured with; every field has a default.

    Attributes:
        process: How its process tasks start.
        stop_timeout: Seconds a task has to end after a cancel() given no
            timeout, before it is killed: a Task's, a Scope's or the
            runtime's.
        stop_share: What a cancel given seconds, or none, gives each level
            down of its timeout, in (0, 1]: ReducedTimeout's share.
        kill_timeout: Seconds a task has to end after its hard stop, before
            it is lost, unless its cancel's policy gives its own; a task on a
            thread is lost at once.
        default_target: Where spawn() puts a task given no target, in every
            process of the runtime; SCHED needs the runtime's spawner.
    """

    process: ProcessConfig = field(default_factory=ProcessConfig)
    stop_timeout: float = 5.0
    stop_share: float = ReducedTimeout.share
    kill_timeout: float = 1.0
    default_target: Target = Target.LOCAL

    def __post_init__(self) -> None:
        """Validate the fields; ValueError if one is invalid, TypeError for a
        default_target that is not a Target."""
        # Kept as floats, set past the frozen dataclass's own __setattr__: the
        # runtime calculates with them as it stops its tasks
        stop = _check_positive("stop_timeout", self.stop_timeout)
        object.__setattr__(self, "stop_timeout", stop)
        kill = check_kill_timeout(self.kill_timeout)
        object.__setattr__(self, "kill_timeout", kill)
        share = self.stop_share
        numeric = isinstance(share, int | float) and not isinstance(share, bool)
        if not numeric or not 0 < share <= 1:
            raise ValueError(f"stop_share must be in (0, 1], not {share!r}")
        if not isinstance(self.default_target, Target):
            kind = type(self.default_target).__name__
            raise TypeError(f"default_target must be a Target, not {kind}")

    @classmethod
    def from_config(cls, section: Mapping[str, Any]) -> Config:
        """The config a section gives, a key left out keeping its default.

        A timeout is seconds, or a duration string such as "500ms" or "1m30s";
        stop_share is a number; default_target is a Target's value: local,
        sched or isolated.

        Raises:
            ValueError: If a key is unknown, or a value invalid.
        """
        _check_keys("runtime", section, {f.name for f in fields(cls)})
        process = _subsection(section, "process")
        _check_keys("runtime process", process, {f.name for f in fields(ProcessConfig)})
        given: dict[str, Any] = {
            name: _seconds(name, section[name])
            for name in ("stop_timeout", "kill_timeout")
            if name in section
        }
        if "stop_share" in section:
            given["stop_share"] = section["stop_share"]
        if "default_target" in section:
            given["default_target"] = _target(section["default_target"])
        return cls(process=ProcessConfig(**process), **given)


def _check_positive(name: str, value: float) -> float:
    """*value* as a float; ValueError unless a positive, finite number, also
    as that float."""
    try:
        valid = not isinstance(value, bool) and 0 < value < math.inf
        if valid and 0 < (number := float(value)) < math.inf:
            return number
    except OverflowError:  # an int too large for one
        pass
    raise ValueError(
        f"{name} must be a positive, finite number of seconds, not {value!r}"
    )


def _check_keys(where: str, section: Mapping[str, Any], known: set[str]) -> None:
    """Raise ValueError for a *section* that is not a mapping, or a key of it
    outside *known*."""
    _check_mapping(f"the {where} section", section)
    unknown = sorted(set(section) - known)
    if unknown:
        raise ValueError(f"unknown {where} keys {unknown}; known: {sorted(known)}")


def _check_mapping(what: str, value: Any) -> None:
    """Raise ValueError unless *value* is a mapping."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a mapping, not {value!r}")


def _subsection(section: Mapping[str, Any], key: str) -> Any:
    """*section*'s *key*, an empty mapping for none or None (no value in YAML)."""
    value = section.get(key)
    return _NO_SECTION if value is None else value


def _target(value: Any) -> Target:
    """*value*, a Target's value, as that Target."""
    try:
        return Target(value)
    except ValueError:
        known = [t.value for t in Target]
        raise ValueError(
            f"default_target must be one of {known}, not {value!r}"
        ) from None


def _seconds(name: str, value: Any) -> float:
    """*value* in seconds: a number, or a duration string such as "2s"."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"{name} must be seconds or a duration, not {value!r}")
    if not isinstance(value, str):
        return float(value)
    try:
        return delta_to_secs(value)
    except ValueError:
        raise ValueError(
            f"{name} must be seconds or a duration, not {value!r}"
        ) from None


# The config of a runtime given none; frozen, so one instance serves every one
DEFAULT_CONFIG = Config()
