# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The cancel a task sends to the process that runs it: with the deadline it
gave, read without the runtime's lock."""

from __future__ import annotations

import math
from typing import cast

from appinfra.runtime.core.cancel.node import Member
from appinfra.runtime.core.cancel.timeout import (
    FlatTimeout,
    ReducedTimeout,
    TimeoutContext,
)
from appinfra.testing import FakeClock
from tests.helpers.reach import context


class RacedTask:
    """What cancel_to_send() reads of a task a cancel with no deadline
    reached first; a tighter cancel's writes land as deadline_by is read, in
    the order _set_deadline() makes them: deadline_by, then deadline."""

    def __init__(self, tighter: tuple[float, TimeoutContext]) -> None:
        self.cancelled: TimeoutContext | None = context(FlatTimeout(math.inf))
        self.deadline = math.inf
        self._by: tuple[float, TimeoutContext] | None = None
        self._tighter: tuple[float, TimeoutContext] | None = tighter

    @property
    def deadline_by(self) -> tuple[float, TimeoutContext] | None:
        by = self._by
        if (tighter := self._tighter) is not None:  # lands after this read
            self._by, self.deadline, self._tighter = tighter, tighter[0], None
        return by


def test_a_tighter_cancel_between_the_reads_never_mixes_two_cancels() -> None:
    """The first cancel with its own deadline, or the tighter one with its:
    never one with the other's deadline."""
    with FakeClock(start=1000.0, modules=["appinfra.runtime.core.cancel.node"]):
        task = RacedTask((1010.0, context(ReducedTimeout(10.0))))
        sent = Member.cancel_to_send(cast(Member, task))
    assert sent is not None
    assert (sent.policy, sent.timeout) in (
        (FlatTimeout(math.inf), math.inf),
        (ReducedTimeout(10.0), 10.0),
    )
