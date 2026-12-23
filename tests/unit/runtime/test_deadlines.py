# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The kill deadlines of cancelled tasks: one timer armed for the earliest."""

from __future__ import annotations

import pytest

from appinfra.runtime.core.cancel import deadlines
from appinfra.runtime.core.cancel.deadlines import Deadlines


def test_only_a_deadline_earlier_than_the_armed_one_arms_a_timer() -> None:
    d = Deadlines()
    assert d.add((5.0, 1))
    assert [d.add((at, i)) for i, at in enumerate([5.0, 6.0, 7.0], 2)] == [
        False,
        False,
        False,
    ]
    assert d.add((4.0, 5))


def test_a_timer_takes_what_is_due_and_arms_for_the_next() -> None:
    d = Deadlines()
    for i, at in enumerate([3.0, 1.0, 2.0, 9.0]):
        d.add((at, i))
    assert d.due(2.5) == ([(1.0, 1), (2.0, 2)], 3.0)
    assert d.due(9.0) == ([(3.0, 0), (9.0, 3)], None)


def test_a_stale_timer_arms_nothing_twice() -> None:
    """One armed for a later deadline that an earlier one replaced finds the
    next already armed."""
    d = Deadlines()
    d.add((5.0, 1))  # armed for 5
    d.add((1.0, 2))  # armed for 1
    assert d.due(1.0) == ([(1.0, 2)], 5.0)
    assert d.add((6.0, 3)) is False
    assert d.due(4.0) == ([], None)  # a stale timer: 5 is armed already
    assert d.due(5.0) == ([(5.0, 1)], 6.0)


def test_a_timer_takes_a_batch_and_rearms_at_once_for_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deadlines, "BATCH", 2)
    d = Deadlines()
    for i in range(5):
        d.add((float(i), i))
    assert d.due(10.0) == ([(0.0, 0), (1.0, 1)], 2.0)
    assert d.due(10.0) == ([(2.0, 2), (3.0, 3)], 4.0)
    assert d.due(10.0) == ([(4.0, 4)], None)
