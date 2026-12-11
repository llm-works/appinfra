# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A job's slot in its Scheduler worker: when it is given back and taken
again."""

from __future__ import annotations

import pytest

from appinfra.runtime.scheduler.slot import Slot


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
