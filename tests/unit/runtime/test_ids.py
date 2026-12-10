# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""TaskIds: a process's task ids, from a block of its own."""

from __future__ import annotations

import pytest

from appinfra.runtime.core.ids import BLOCK_SIZE, TaskIds, check_in_block


class TestTaskIds:
    def test_ids_count_up_from_the_blocks_first(self) -> None:
        ids = TaskIds(3)
        first = 3 * BLOCK_SIZE + 1
        assert [ids.take(), ids.take()] == [first, first + 1]

    def test_the_root_runtimes_first_id_is_1(self) -> None:
        assert TaskIds(0).take() == 1

    def test_two_blocks_share_no_id(self) -> None:
        assert TaskIds(1).take() // BLOCK_SIZE != TaskIds(2).take() // BLOCK_SIZE

    def test_a_block_used_up_raises(self) -> None:
        ids = TaskIds(1)
        ids._next = 2 * BLOCK_SIZE - 1  # Private: the block's last id is next
        assert ids.take() == 2 * BLOCK_SIZE - 1
        with pytest.raises(RuntimeError, match="used up"):
            ids.take()


class TestCheckInBlock:
    def test_the_root_runtimes_ids_are_block_zero(self) -> None:
        assert check_in_block(BLOCK_SIZE - 1, 0) == BLOCK_SIZE - 1
        with pytest.raises(RuntimeError, match="used up"):
            check_in_block(BLOCK_SIZE, 0)
