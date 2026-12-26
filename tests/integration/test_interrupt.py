# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""appinfra.interrupt: its handlers, and what they do with a signal.

No signal here comes where one may do harm (docs/api/interrupt.md): each is raised
in the test's own code, or in a stand-in for a wait.
"""

import signal
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from appinfra import interrupt

DUE = 5.0  # seconds; only a wait that fails to end takes them


@pytest.fixture
def before() -> Iterator[Mock]:
    """The program's own handler, set for both signals."""
    handler = Mock(return_value=None)
    replaced = interrupt.install(handler)
    yield handler
    interrupt.restore(replaced)


@pytest.fixture
def noted(before: Mock) -> Iterator[interrupt.Noted]:
    """A Noted that has begun."""
    noted = interrupt.Noted()
    noted.begin()
    yield noted
    noted.end()


def test_install_and_restore(before: Mock) -> None:
    """Both signals' handlers are set, and put back."""
    handler = Mock()
    replaced = interrupt.install(handler)
    now = [signal.getsignal(s) for s in interrupt.SIGNALS]
    interrupt.restore(replaced)
    assert now == [handler] * 2
    assert [signal.getsignal(s) for s in interrupt.SIGNALS] == [before] * 2


def test_a_handler_not_set_from_python_is_left_alone(before: Mock) -> None:
    """Python cannot put it back."""
    interrupt.restore({signal.SIGINT: None})
    assert signal.getsignal(signal.SIGINT) is before


@pytest.mark.parametrize("signum", interrupt.SIGNALS)
def test_a_signal_is_noted(
    noted: interrupt.Noted, before: Mock, signum: signal.Signals
) -> None:
    """It raises nothing, and a second one right after it is dropped."""
    count = interrupt.noted()
    signal.raise_signal(signum)
    signal.raise_signal(signum)
    assert noted.came is signum
    assert interrupt.noted() == count + 1
    before.assert_not_called()


@pytest.mark.parametrize("python_function", [True, False])
def test_a_later_one_goes_to_the_handler_before(
    before: Mock, monkeypatch: pytest.MonkeyPatch, python_function: bool
) -> None:
    """The loop may be stuck: KeyboardInterrupt, if there is no such handler."""
    now = 0.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(interrupt, "time", clock)
    noted = interrupt.Noted()
    noted._before = {signal.SIGINT: before if python_function else signal.SIG_DFL}
    noted._note(signal.SIGINT, None)
    now = interrupt.PATIENCE
    if python_function:
        noted._note(signal.SIGINT, None)
        before.assert_called_once_with(signal.SIGINT, None)
    else:
        with pytest.raises(KeyboardInterrupt):
            noted._note(signal.SIGINT, None)


class TestWait:
    """Noted.wait()."""

    def test_an_event_ends_it(self, noted: interrupt.Noted) -> None:
        """As Event.wait()."""
        event = threading.Event()
        assert not noted.wait(event, 0)
        event.set()
        assert noted.wait(event, DUE)

    def test_a_signal_before_it_ends_it(self, noted: interrupt.Noted) -> None:
        """It does not begin."""
        event = Mock()
        signal.raise_signal(signal.SIGTERM)
        assert noted.wait(event, DUE)
        event.wait.assert_not_called()

    def test_a_signal_in_it_ends_it(self, noted: interrupt.Noted) -> None:
        """It blocks for a short time at once, and looks."""

        def wait(secs: float) -> bool:
            assert secs <= 0.1
            signal.raise_signal(signal.SIGTERM)
            return False

        event = Mock(wait=Mock(side_effect=wait))
        assert noted.wait(event, DUE)
        event.wait.assert_called_once()
