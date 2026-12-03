# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""@uninterrupted: an async function that is told to stop by its token alone."""

from __future__ import annotations

import inspect
import weakref
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Coroutine[Any, Any, Any]])

# Set on the function, naming the function: a bound method reads it through
# to its function, and a wrapper that copied the function's attributes
# (functools.wraps()) holds a mark that is not its own. A weak reference: a
# function that held itself would be freed only by the cycle collector
_MARK = "_appinfra_uninterrupted"


def uninterrupted(fn: F) -> F:
    """Mark the async function *fn* as one a stop does not interrupt.

    A task's stop stops its token, and for an async function it also raises
    CancelledError at the await the function is parked on. A marked function
    gets the token alone, as a plain function does: it awaits
    ``this_task().token.stopped()`` or checks ``is_set()``, and returns at a
    point it chooses, so a step it has begun is finished. It must look at
    its token often enough to return within the time its stop is given. One
    whose token is stopped before it has begun is not called, as any task.

    The mark is the function's: *fn* is returned as it is, not wrapped, so a
    process that imports it by name finds it marked. A callable made from it
    (``functools.partial``, another decorator's wrapper, also one made with
    ``functools.wraps``) is not marked: a stop cancels it as any other.

    Raises:
        TypeError: If *fn* is not an async function. Nothing interrupts a
            plain function, which has only its token already.
    """
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(
            f"@uninterrupted is for an async function, not {_described(fn)}: "
            "nothing interrupts any other"
        )
    setattr(fn, _MARK, weakref.ref(fn))
    return fn


def is_uninterrupted(fn: Callable[..., Any]) -> bool:
    """True if *fn* is marked @uninterrupted: the function, a method bound to
    it, or an object whose __call__ is marked. A mark counts only on the
    function it was set on: one a wrapper copied from the function it wraps
    names that function, not the wrapper."""
    # A classmethod __call__ is a method bound to the class
    call = getattr(type(fn), "__call__", None)
    return _own_mark(getattr(fn, "__func__", fn)) or _own_mark(
        getattr(call, "__func__", call)
    )


def _own_mark(fn: object) -> bool:
    """True if *fn* carries the mark, and the mark is its own."""
    mark = getattr(fn, _MARK, None)
    return isinstance(mark, weakref.ref) and mark() is fn


def _described(fn: object) -> str:
    """What *fn* is, for the error that refuses it."""
    if inspect.isasyncgenfunction(fn):
        return "an async generator function"
    if inspect.isfunction(fn) or inspect.ismethod(fn):
        return "a plain function"
    return f"a {type(fn).__name__}"
