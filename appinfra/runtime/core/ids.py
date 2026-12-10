# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""TaskIds: the ids of the tasks a process task's child spawns."""

from __future__ import annotations

import threading

# The task ids a process has of its own: the root runtime's are below it, and
# those of its n-th child process from n * BLOCK on
BLOCK = 1 << 40


def check_in_block(task_id: int, block: int) -> int:
    """*task_id*, an id of *block*; RuntimeError once the block is used up."""
    if task_id >= (block + 1) * BLOCK:
        raise RuntimeError(f"the process has used up its {BLOCK} task ids")
    return task_id


class TaskIds:
    """In a process task's child: the ids of the tasks it spawns, from the
    block the root runtime numbered it with at its start. Nothing is asked of
    the root, and ids are unique across the process tree."""

    def __init__(self, block: int) -> None:
        self._block = block
        self._lock = threading.Lock()
        self._next = block * BLOCK

    def take(self) -> int:
        """The next id; never waits. RuntimeError once the block is used up."""
        with self._lock:
            task_id = self._next
            self._next += 1
        return check_in_block(task_id, self._block)
