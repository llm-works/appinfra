# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""spawn()'s arguments, checked and made plain as the caller passes them."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from .task import Target


def _async_callable(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* makes a coroutine or an async generator."""
    return _makes_coroutine(fn) or _makes_async_gen(fn)


def _makes_coroutine(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* makes a coroutine."""
    return _is_or_calls(fn, inspect.iscoroutinefunction)


def _makes_async_gen(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* makes an async generator."""
    return _is_or_calls(fn, inspect.isasyncgenfunction)


def _check_has_result(fn: Callable[..., Any]) -> None:
    """TypeError if *fn* is an async generator function, which no task runs."""
    if _makes_async_gen(fn):
        raise TypeError(
            "an async generator function has no result to wait for: "
            "iterate it in a coroutine function"
        )


def _is_or_calls(fn: Callable[..., Any], test: Callable[[object], bool]) -> bool:
    """True if *test* holds for *fn*, or for the __call__ of an object."""
    if test(fn):
        return True
    call = getattr(type(fn), "__call__", None)
    return not inspect.isfunction(fn) and test(call)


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
