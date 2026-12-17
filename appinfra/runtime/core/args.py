# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""spawn()'s arguments, checked and made plain as the caller passes them."""

from __future__ import annotations

from .task import Target


def _task_name(name: object) -> str | None:
    """spawn()'s *name* as a plain str; TypeError if not a string or None."""
    if name is None:
        return None
    if not isinstance(name, str):
        raise TypeError(f"task name must be a string, not {type(name).__name__}")
    return str.__str__(name)


def _task_target(target: object, default: Target) -> Target:
    """spawn()'s *target*, *default* for None; TypeError if not a Target, a
    member's value included."""
    if target is None:
        return default
    if not isinstance(target, Target):
        raise TypeError(f"target must be a Target, not {type(target).__name__}")
    return target


def _lg_suffix(suffix: object) -> str | None:
    """spawn()'s *derive_lg* as a plain str; TypeError or ValueError if invalid."""
    if suffix is None:
        return None
    if not isinstance(suffix, str):
        raise TypeError(f"derive_lg must be a string, not {type(suffix).__name__}")
    plain = str.__str__(suffix)  # checked as what it becomes, not as its class says
    if not plain:
        raise ValueError("derive_lg must not be empty")
    return plain
