# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""@uninterrupted: an async function that is told to stop by its token alone."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Coroutine[Any, Any, Any]])

# Set on the function itself: a bound method reads it through to its function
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
    (``functools.partial``, another decorator's wrapper) is not marked.

    Raises:
        TypeError: If *fn* is not an async function. Nothing interrupts a
            plain function, which has only its token already.
    """
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(
            f"@uninterrupted is for an async function, not {_described(fn)}: "
            "nothing interrupts any other"
        )
    setattr(fn, _MARK, True)
    return fn


def is_uninterrupted(fn: Callable[..., Any]) -> bool:
    """True if *fn* is marked @uninterrupted: the function, a method bound to
    it, or an object whose __call__ is marked."""
    if getattr(fn, _MARK, False) is True:
        return True
    return getattr(getattr(type(fn), "__call__", None), _MARK, False) is True


def _described(fn: object) -> str:
    """What *fn* is, for the error that refuses it."""
    if inspect.isasyncgenfunction(fn):
        return "an async generator function"
    if inspect.isfunction(fn) or inspect.ismethod(fn):
        return "a plain function"
    return f"a {type(fn).__name__}"
