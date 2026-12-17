# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The kind of a callable: whether calling it makes a coroutine or an async
generator. Imports nothing of the runtime's: the task module uses it."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any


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
