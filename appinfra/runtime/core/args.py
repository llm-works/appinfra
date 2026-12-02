# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""spawn()'s arguments, checked and made plain as the caller passes them."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any


def _async_callable(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* makes something only a loop can run: a coroutine
    function or an async generator function, or an object whose __call__ is
    one."""
    return _makes_coroutine(fn) or _makes_async_gen(fn)


def _makes_coroutine(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* makes a coroutine: a coroutine function, or an
    object whose __call__ is one."""
    return _is_or_calls(fn, inspect.iscoroutinefunction)


def _makes_async_gen(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* makes an async generator: an async generator
    function, or an object whose __call__ is one."""
    return _is_or_calls(fn, inspect.isasyncgenfunction)


def _is_or_calls(fn: Callable[..., Any], test: Callable[[object], bool]) -> bool:
    """True if *test* holds for *fn*, or for the __call__ of an object."""
    if test(fn):
        return True
    call = getattr(type(fn), "__call__", None)
    return not inspect.isfunction(fn) and test(call)


def _task_name(name: object) -> str | None:
    """spawn()'s *name* as a plain str: bypassing a subclass's own __str__,
    whose formatting or pickling could fail on the loop, a channel in
    another process or in a child,
    where the caller never sees it. A StrEnum becomes its value.

    Raises:
        TypeError: If *name* is not a string or None.
    """
    if name is None:
        return None
    if not isinstance(name, str):
        raise TypeError(f"task name must be a string, not {type(name).__name__}")
    return str.__str__(name)


def _lg_suffix(suffix: object) -> str | None:
    """spawn()'s *derive_lg* as a plain str, as *name* is (_task_name()): it
    is pickled to a process task's child too.

    Raises:
        TypeError: If *suffix* is not a string or None.
        ValueError: If it is empty: the derived logger would be named as the
            runtime's, with a trailing slash.
    """
    if suffix is None:
        return None
    if not isinstance(suffix, str):
        raise TypeError(f"derive_lg must be a string, not {type(suffix).__name__}")
    plain = str.__str__(suffix)  # checked as what it becomes, not as its class says
    if not plain:
        raise ValueError("derive_lg must not be empty")
    return plain
