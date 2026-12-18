# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The call threads of this_task().call(), one thread's loop run inline."""

from __future__ import annotations

import queue
from collections.abc import Callable

import pytest

from appinfra.runtime.core import calls


class _TookNextError(Exception):
    """Raised by the work the thread takes after its wait: it took it."""


def _next() -> Callable[[], None]:
    raise _TookNextError


class _ClaimTakenElsewhere:
    """A wait that times out as a call claims this thread, the call's work
    then taken by another idle thread: the next wait gets the next work."""

    def __init__(self) -> None:
        self._timed_out = False

    def get(self, block: bool = True, timeout: float | None = None) -> calls.Work:
        if not self._timed_out:
            self._timed_out = True
            raise queue.Empty
        return _next

    def empty(self) -> bool:
        return False  # the claim's work, put as the wait ended

    def get_nowait(self) -> calls.Work:
        raise queue.Empty  # the other thread took it


def test_a_thread_whose_claim_another_took_waits_again() -> None:
    threads = calls._Threads(30.0)
    threads._work = _ClaimTakenElsewhere()  # type: ignore[assignment]
    with pytest.raises(_TookNextError):  # not queue.Empty, which ended the thread
        threads._serve(lambda: lambda: None)
