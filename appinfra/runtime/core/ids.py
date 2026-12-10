# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""TaskIds: the ids of the tasks a process's runtime spawns."""

from __future__ import annotations

import threading

# The task ids a process has of its own: the root runtime's are block 0, and
# those of its n-th child process block n
BLOCK_SIZE = 1 << 40


def check_in_block(task_id: int, block: int) -> int:
    """*task_id*, an id of *block*; RuntimeError once the block is used up."""
    if task_id >= (block + 1) * BLOCK_SIZE:
        raise RuntimeError(f"the process has used up its {BLOCK_SIZE} task ids")
    return task_id


class TaskIds:
    """The ids of the tasks a process spawns, from its block: the root
    runtime's is 0, and a process task's child is numbered one by the root at
    its start. Nothing is asked of another process, and ids are unique across
    the process tree."""

    def __init__(self, block: int) -> None:
        self._block = block
        self._lock = threading.Lock()
        self._next = block * BLOCK_SIZE + 1

    def take(self) -> int:
        """The next id; never waits. RuntimeError once the block is used up."""
        with self._lock:
            task_id = self._next
            self._next += 1
        return check_in_block(task_id, self._block)
