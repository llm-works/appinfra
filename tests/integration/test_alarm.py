# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for alarm_timeout, the SIGALRM-based timeout for a block of code.

Expiry is mostly exercised by calling the installed handler directly;
test_expiry_interrupts_a_blocked_wait lets the kernel deliver SIGALRM.
"""

import contextlib
import gc
import signal
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from appinfra.alarm import alarm_timeout

pytestmark = pytest.mark.skipif(
    not hasattr(signal, "SIGALRM"), reason="Requires SIGALRM (Unix only)"
)


class _ExpiredError(Exception):
    pass


def _sentinel_handler(signum: int, frame: Any) -> None:
    pass


def _fire_installed_handler() -> None:
    """Run the SIGALRM handler as the kernel would on expiry."""
    signal.getsignal(signal.SIGALRM)(signal.SIGALRM, None)


@pytest.fixture(autouse=True)
def _restore_sigalrm() -> Iterator[None]:
    """Leave SIGALRM's handler and timer as each test found them."""
    before = signal.getsignal(signal.SIGALRM)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, before)


def test_expiry_interrupts_a_blocked_wait() -> None:
    """The wait would block 5 s; the 50 ms timer interrupts it. A late signal only
    delays the interruption, so no elapsed time is asserted."""
    with pytest.raises(_ExpiredError), alarm_timeout(0.05, _ExpiredError):
        threading.Event().wait(5.0)


def test_expiry_raises_the_given_exception() -> None:
    with pytest.raises(_ExpiredError), alarm_timeout(5.0, _ExpiredError):
        _fire_installed_handler()


class _ExpiresOnDel:
    """Fires the installed handler from __del__, where Python reports the
    exception it raises as unraisable and goes on."""

    def __del__(self) -> None:
        _fire_installed_handler()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_an_expiry_swallowed_by_a_finalizer_is_raised_at_the_end() -> None:
    """The expiry lands in a __del__: its exception is lost there, and the
    block runs on to its end, which raises it."""
    with pytest.raises(_ExpiredError), alarm_timeout(5.0, _ExpiredError):
        obj = _ExpiresOnDel()
        del obj


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_an_expiry_swallowed_by_a_gc_callback_is_raised_at_the_end() -> None:
    """The expiry lands in a gc callback, as it can on a collection the block
    triggers: lost there, raised at the block's end. The callback is added
    inside the block, so no collection before the handler is installed can
    use it up."""
    armed = [True]

    def in_gc(phase: str, info: dict[str, Any]) -> None:
        if phase == "start" and armed[0]:
            armed[0] = False
            _fire_installed_handler()

    with pytest.raises(_ExpiredError), alarm_timeout(5.0, _ExpiredError):
        gc.callbacks.append(in_gc)
        try:
            gc.collect()
        finally:
            gc.callbacks.remove(in_gc)


def test_an_expiry_the_block_catches_is_raised_at_the_end() -> None:
    """The block catches the timeout and carries on: its deadline has still
    passed, so the block ends with it."""
    with (
        pytest.raises(_ExpiredError),
        alarm_timeout(5.0, _ExpiredError),
        contextlib.suppress(_ExpiredError),  # the block catches it
    ):
        _fire_installed_handler()


def test_an_expiry_as_the_timer_is_disarmed_still_restores_the_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timer fires as the block ends: the handler raises inside the
    finally, right after the disarm, and the previous handler is put back
    all the same."""
    signal.signal(signal.SIGALRM, _sentinel_handler)
    real_setitimer = signal.setitimer

    def setitimer(which: int, seconds: float, *args: float) -> tuple[float, float]:
        result = real_setitimer(which, seconds, *args)
        if seconds == 0:
            _fire_installed_handler()
        return result

    monkeypatch.setattr(signal, "setitimer", setitimer)
    with pytest.raises(_ExpiredError), alarm_timeout(5.0, _ExpiredError):
        pass
    assert signal.getsignal(signal.SIGALRM) is _sentinel_handler


def test_disarms_the_timer_after_the_block() -> None:
    with alarm_timeout(5.0, _ExpiredError):
        pass
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_sub_second_timeout_arms_the_timer() -> None:
    with alarm_timeout(0.5, _ExpiredError):
        remaining, _ = signal.getitimer(signal.ITIMER_REAL)
    assert 0.0 < remaining <= 0.5


def test_zero_timeout_arms_nothing() -> None:
    signal.signal(signal.SIGALRM, _sentinel_handler)
    with alarm_timeout(0, _ExpiredError):
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
        assert signal.getsignal(signal.SIGALRM) is _sentinel_handler


def test_restores_the_previous_handler() -> None:
    signal.signal(signal.SIGALRM, _sentinel_handler)
    with alarm_timeout(5.0, _ExpiredError):
        assert signal.getsignal(signal.SIGALRM) is not _sentinel_handler
    assert signal.getsignal(signal.SIGALRM) is _sentinel_handler


def test_restores_the_previous_handler_after_expiry() -> None:
    signal.signal(signal.SIGALRM, _sentinel_handler)
    with pytest.raises(_ExpiredError), alarm_timeout(5.0, _ExpiredError):
        _fire_installed_handler()
    assert signal.getsignal(signal.SIGALRM) is _sentinel_handler
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_restores_the_default_handler() -> None:
    """SIG_DFL is 0, so a truthiness check on the saved handler would skip it."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    with alarm_timeout(5.0, _ExpiredError):
        pass
    assert signal.getsignal(signal.SIGALRM) == signal.SIG_DFL


def test_leaves_a_handler_not_installed_from_python_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """getsignal returns None for a handler installed from C. It could not be put
    back, so the block runs without a timeout and the handler is not replaced."""
    real_getsignal = signal.getsignal
    signal.signal(signal.SIGALRM, _sentinel_handler)
    monkeypatch.setattr(
        signal,
        "getsignal",
        lambda signum: None if signum == signal.SIGALRM else real_getsignal(signum),
    )

    with alarm_timeout(5.0, _ExpiredError):
        assert real_getsignal(signal.SIGALRM) is _sentinel_handler
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_runs_the_block_without_a_timeout_off_the_main_thread() -> None:
    signal.signal(signal.SIGALRM, _sentinel_handler)
    seen: dict[str, Any] = {}

    def worker() -> None:
        try:
            with alarm_timeout(5.0, _ExpiredError):
                seen["handler"] = signal.getsignal(signal.SIGALRM)
                seen["timer"] = signal.getitimer(signal.ITIMER_REAL)
        except BaseException as e:
            seen["error"] = e

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert "error" not in seen
    assert seen["handler"] is _sentinel_handler
    assert seen["timer"] == (0.0, 0.0)


def test_leaves_an_outer_timer_alone() -> None:
    signal.signal(signal.SIGALRM, _sentinel_handler)
    signal.setitimer(signal.ITIMER_REAL, 60.0)

    with alarm_timeout(0.5, _ExpiredError):
        assert signal.getsignal(signal.SIGALRM) is _sentinel_handler
        assert signal.getitimer(signal.ITIMER_REAL)[0] > 0.5

    assert signal.getsignal(signal.SIGALRM) is _sentinel_handler
    assert signal.getitimer(signal.ITIMER_REAL)[0] > 0.5
