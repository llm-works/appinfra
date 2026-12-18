# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""@uninterrupted: an async function that is told to stop by its stop alone."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

from .callables import _described, _mark, _marked

F = TypeVar("F", bound=Callable[..., Coroutine[Any, Any, Any]])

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
