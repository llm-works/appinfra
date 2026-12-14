# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What watches a task: its waits, and the tasks it has the main runtime
spawn. The runtime tells it of each; what it does with that is its own."""

from __future__ import annotations

from typing import Protocol, cast

from .chan.waits import Watcher, current_watcher


class TaskWatcher(Watcher, Protocol):
    """Told of a task's waits and spawns, from any thread, rt-io included: it
    must neither wait nor raise."""

    def task_spawned(self) -> None:
        """A task was spawned by the main runtime."""
        ...

    def task_ended(self) -> None:
        """Such a task has ended."""
        ...


def _current_watcher() -> TaskWatcher | None:
    """What watches the caller's task; None if nothing does."""
    return cast("TaskWatcher | None", current_watcher())
