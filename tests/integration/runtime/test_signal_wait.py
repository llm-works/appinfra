# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A signal that does not interrupt the main thread's wait is still handled
while it waits.

The kernel gives it to another thread here, which leaves the main thread in its
wait as a signal does that arrives just before it blocks."""

from __future__ import annotations

import signal
import sys
import threading
from collections.abc import Callable, Iterator
from traceback import walk_stack
from types import FunctionType
from typing import cast

import pytest

from appinfra.runtime import Runtime
from appinfra.runtime.chan import waiter as waiter_module
from appinfra.runtime.chan.waiter import ThreadWaiter
from tests.helpers.lg import quiet_lg
from tests.helpers.runtime import local_config
from tests.helpers.wait import wait_until

# Seconds until a wait the signal did not end is woken: the failure path
DUE = 5.0


@pytest.fixture
def handled() -> Iterator[threading.Event]:
    """Set once SIGUSR1's handler has run, which raises as a Ctrl-C does."""
    ran = threading.Event()

    def interrupt(signum: int, frame: object) -> None:
        ran.set()
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGUSR1, interrupt)
    yield ran
    signal.signal(signal.SIGUSR1, before)


def _main_waits_in(wait: FunctionType) -> bool:
    """True once the main thread, in *wait*, is where a wait blocks."""
    frame = sys._current_frames()[threading.main_thread().ident or 0]
    blocks = frame.f_code.co_filename in (threading.__file__, waiter_module.__file__)
    return blocks and any(f.f_code is wait.__code__ for f, _ in walk_stack(frame))


def _handled_in(
    wait: Callable[[], object], free: Callable[[], object], handled: threading.Event
) -> bool:
    """Whether a signal another thread takes while the main thread is in *wait*,
    a function of Python's own, is handled before *free* ends the wait."""
    while_waiting: list[bool] = []

    def take_the_signal() -> None:
        # Not seen waiting: no signal, which could land outside pytest.raises()
        if wait_until(lambda: _main_waits_in(cast(FunctionType, wait))):
            signal.pthread_kill(threading.get_ident(), signal.SIGUSR1)
            while_waiting.append(handled.wait(DUE))
        free()  # a signal not handled yet is once the wait has returned

    taker = threading.Thread(target=take_the_signal)
    taker.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            wait()
    finally:
        taker.join()
    return while_waiting == [True]


@pytest.mark.parametrize("timeout", [None, DUE * 10])
def test_a_threads_wait_is_interrupted(
    handled: threading.Event, timeout: float | None
) -> None:
    waiter = ThreadWaiter()
    assert _handled_in(lambda: waiter.wait(timeout), waiter.wake, handled)


@pytest.mark.parametrize("timeout", [None, DUE * 10])
def test_a_join_of_a_runtime_not_asked_to_end_is_interrupted(
    handled: threading.Event, timeout: float | None
) -> None:
    with Runtime(quiet_lg(), local_config()) as rt:
        assert _handled_in(lambda: rt.join(timeout), rt.cancel, handled)
