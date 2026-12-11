# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A job's slot in its Scheduler worker: when it is given back and taken
again, and which tasks hold it."""

from __future__ import annotations

import contextvars

import pytest

from appinfra.runtime.slot import Slot, _current_slot, _holding, _waiting


def told() -> tuple[Slot, list[bool]]:
    """A slot, and what it has told: True as it was given back."""
    says: list[bool] = []
    return Slot(says.append), says


class TestSlot:
    def test_a_wait_with_no_task_spawned_keeps_it(self) -> None:
        slot, says = told()
        with slot:
            pass
        assert says == []

    def test_a_task_spawned_and_not_waited_for_keeps_it(self) -> None:
        slot, says = told()
        slot.spawned()
        slot.ended()
        assert says == []

    def test_a_wait_gives_it_back_until_the_wait_ends(self) -> None:
        slot, says = told()
        slot.spawned()
        with slot:
            assert says == [True]
        assert says == [True, False]

    def test_a_wait_gives_it_back_until_the_last_task_has_ended(self) -> None:
        slot, says = told()
        slot.spawned()
        slot.spawned()
        with slot:
            slot.ended()
            assert says == [True]
            slot.ended()
            assert says == [True, False]
        assert says == [True, False]

    def test_a_task_spawned_during_the_wait_gives_it_back(self) -> None:
        """By another task of the job's worker."""
        slot, says = told()
        with slot:
            assert says == []
            slot.spawned()
            assert says == [True]

    def test_waits_at_once_give_it_back_until_the_last_ends(self) -> None:
        slot, says = told()
        slot.spawned()
        with slot:
            with slot:
                pass
            assert says == [True]
        assert says == [True, False]

    def test_a_wait_that_raises_has_ended(self) -> None:
        slot, says = told()
        slot.spawned()
        with pytest.raises(ValueError, match="boom"), slot:
            raise ValueError("boom")
        assert says == [True, False]


class TestHolding:
    def test_a_wait_outside_a_job_gives_nothing_back(self) -> None:
        assert _current_slot() is None
        with _waiting():
            pass

    def test_a_context_made_in_the_block_holds_the_slot(self) -> None:
        """The task's, and that of a task it spawns: a copy of its context."""
        slot, says = told()
        with _holding(slot):
            task = contextvars.copy_context()
        assert _current_slot() is None
        inner = task.run(contextvars.copy_context)
        assert inner.run(_current_slot) is slot
        slot.spawned()
        with inner.run(_waiting):
            assert says == [True]
