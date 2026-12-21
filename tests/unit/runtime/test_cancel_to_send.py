# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The cancel a task sends to the process that runs it: a policy with the
deadline it gave, read without the runtime's lock."""

from __future__ import annotations

import math
from typing import cast

from appinfra.runtime.core.task import _Task
from appinfra.runtime.timeout import Flat, Reduced, TimeoutPolicy
from appinfra.testing import FakeClock


class RacedTask:
    """What cancel_to_send() reads of a task a cancel with no deadline
    reached first; a tighter cancel's writes land as deadline_by is read, in
    the order _set_deadline() makes them: deadline_by, then deadline."""

    def __init__(self, tighter: tuple[float, TimeoutPolicy]) -> None:
        self.cancelled: TimeoutPolicy | None = Flat(math.inf)
        self.deadline = math.inf
        self._by: tuple[float, TimeoutPolicy] | None = None
        self._tighter: tuple[float, TimeoutPolicy] | None = tighter

    @property
    def deadline_by(self) -> tuple[float, TimeoutPolicy] | None:
        by = self._by
        if (tighter := self._tighter) is not None:  # lands after this read
            self._by, self.deadline, self._tighter = tighter, tighter[0], None
        return by


def test_a_tighter_cancel_between_the_reads_never_mixes_two_cancels() -> None:
    """The first cancel's policy with its own deadline, or the tighter one's
    with its: never one's policy with the other's deadline."""
    with FakeClock(start=1000.0, modules=["appinfra.runtime.core.task"]):
        task = RacedTask((1010.0, Reduced(10.0)))
        sent = _Task.cancel_to_send(cast(_Task, task))
    assert sent in (Flat(math.inf), Reduced(10.0))
