# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A job's slot in its Scheduler worker: when it is given back and taken
again."""

from __future__ import annotations

from appinfra.runtime.scheduler.slot import Slot
from appinfra.runtime.waits import _wait_of


def told() -> tuple[Slot, list[bool]]:
    """A slot, and what it has told: True as it was given back."""
    says: list[bool] = []
    return Slot(says.append, scoped=False), says


class TestSlot:
    def test_a_wait_with_no_task_spawned_keeps_it(self) -> None:
        slot, says = told()
        with _wait_of(slot):
            pass
        assert says == []

    def test_a_task_spawned_and_not_waited_for_keeps_it(self) -> None:
        slot, says = told()
        slot.task_spawned()
        slot.task_ended()
        assert says == []

    def test_a_wait_gives_it_back_until_the_wait_ends(self) -> None:
        slot, says = told()
        slot.task_spawned()
        with _wait_of(slot):
            assert says == [True]
        assert says == [True, False]

    def test_a_wait_gives_it_back_until_the_last_task_has_ended(self) -> None:
        slot, says = told()
        slot.task_spawned()
        slot.task_spawned()
        with _wait_of(slot):
            slot.task_ended()
            assert says == [True]
            slot.task_ended()
            assert says == [True, False]
        assert says == [True, False]

    def test_a_task_spawned_during_the_wait_gives_it_back(self) -> None:
        """By another task of the job's worker."""
        slot, says = told()
        with _wait_of(slot):
            assert says == []
            slot.task_spawned()
            assert says == [True]

    def test_waits_at_once_give_it_back_until_the_last_ends(self) -> None:
        slot, says = told()
        slot.task_spawned()
        with _wait_of(slot):
            with _wait_of(slot):
                pass
            assert says == [True]
        assert says == [True, False]

    def test_a_wait_that_ends_as_it_is_told_of_is_told_of_after(self) -> None:
        """As where a garbage collection closes a coroutine that waits."""
        says: list[bool] = []

        def tell(free: bool) -> None:
            says.append(free)
            if free:
                assert slot._lock.acquire(blocking=False), "the wait's end would hang"
                slot._lock.release()
                slot.wait_ended()
                assert says == [True]

        slot = Slot(tell, scoped=False)
        slot.wait_began()
        slot.task_spawned()
        assert says == [True, False]
