# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""@uninterrupted: an async function that is told to stop by its stop alone."""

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

    Its stop raises no CancelledError in it: it sees its stop alone
    (``this_task().stop``) and returns at a point it chooses. *fn* is
    returned as it is; a callable made from it (``functools.partial``,
    another decorator's wrapper) is not marked.
    """
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(
            f"@uninterrupted is for an async function, not {_described(fn)}: "
            "nothing interrupts any other"
        )
    _mark(fn, _MARK)
    return fn


def is_uninterrupted(fn: Callable[..., Any]) -> bool:
    """True if *fn* is marked @uninterrupted: the function, a method bound to
    it, or an object whose __call__ is marked."""
    return _marked(fn, _MARK)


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
    """What *fn* is, for the error that refuses it."""
    if inspect.isasyncgenfunction(fn):
        return "an async generator function"
    if inspect.isfunction(fn) or inspect.ismethod(fn):
        return "a plain function"
    return f"a {type(fn).__name__}"
