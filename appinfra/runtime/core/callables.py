# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The kind of a callable: whether calling it makes a coroutine or an async
generator, and the marks its decorators set on it. Imports nothing of the
runtime's: the task module uses it."""

from __future__ import annotations

import inspect
import weakref
from collections.abc import Callable
from typing import Any

# @sync_lane's mark: an async function that does its work in sync calls
_SYNC_LANE = "_appinfra_sync_lane"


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


def _on_sync_lane(fn: Callable[..., Any]) -> bool:
    """True if *fn* is marked @sync_lane."""
    return _marked(fn, _SYNC_LANE)


# A mark is set on the function, naming the function: a bound method reads it
# through to its function, and a wrapper that copied the function's attributes
# (functools.wraps()) holds a mark that is not its own. A weak reference: a
# function that held itself would be freed only by the cycle collector


def _marked(fn: Callable[..., Any], name: str) -> bool:
    """True if *fn* carries the mark *name*: the function, a method bound to
    it, or an object whose __call__ carries it."""
    # A classmethod __call__ is a method bound to the class
    call = getattr(type(fn), "__call__", None)
    return _own_mark(getattr(fn, "__func__", fn), name) or _own_mark(
        getattr(call, "__func__", call), name
    )


def _mark(fn: Callable[..., Any], name: str) -> None:
    """Set the mark *name* on *fn*, naming *fn*."""
    setattr(fn, name, weakref.ref(fn))


def _own_mark(fn: object, name: str) -> bool:
    """True if *fn* carries the mark *name*, and the mark is its own."""
    mark = getattr(fn, name, None)
    return isinstance(mark, weakref.ref) and mark() is fn


def _described(fn: object) -> str:
    """What *fn* is, for the error that refuses it as a decorator's."""
    if inspect.isasyncgenfunction(fn):
        return "an async generator function"
    if inspect.isfunction(fn) or inspect.ismethod(fn):
        return "a plain function"
    return f"a {type(fn).__name__}"
