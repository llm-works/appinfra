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
from collections.abc import Iterator

import pytest

from appinfra.runtime.chan.waiter import ThreadWaiter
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


def _main_waits() -> bool:
    """True once the main thread is in a ThreadWaiter's wait."""
    frame = sys._current_frames()[threading.main_thread().ident or 0]
    return frame.f_code.co_filename == ThreadWaiter.wait.__code__.co_filename


@pytest.mark.parametrize("timeout", [None, DUE * 10])
def test_a_signal_another_thread_takes_ends_the_main_threads_wait(
    handled: threading.Event, timeout: float | None
) -> None:
    waiter = ThreadWaiter()
    while_waiting: list[bool] = []

    def take_the_signal() -> None:
        wait_until(_main_waits)
        signal.pthread_kill(threading.get_ident(), signal.SIGUSR1)
        while_waiting.append(handled.wait(DUE))
        waiter.wake()  # not handled: it is once the wait has returned

    taker = threading.Thread(target=take_the_signal)
    taker.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            waiter.wait(timeout)
    finally:
        taker.join()
    assert while_waiting == [True]
