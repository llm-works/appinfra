# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Runtime helpers for tests: a config that states its target, a runtime's
log thread started, and a finalizer probe."""

from typing import Any

from appinfra.runtime import Config, Runtime, Target
from appinfra.runtime.core.task import _STARTING

# Seconds the process task that starts the log thread may take: the failure path
_DUE = 60.0


def local_config(**fields: Any) -> Config:
    """A runtime Config whose default_target is LOCAL, whatever Config's own is."""
    return Config(default_target=Target.LOCAL, **fields)


def with_log_thread(rt: Runtime) -> Runtime:
    """*rt*, its log thread started by a process task run to its end: a test
    that checks for threads left behind finds it there before."""
    rt.spawn(_nothing, target=Target.ISOLATED).wait(_DUE)
    return rt


def _nothing() -> None:
    """A process task's call that does nothing."""


class Finalized:
    """A task argument that records, when finalized, whether the lock every
    task start takes was held."""

    def __init__(self, seen: list[bool]) -> None:
        self._seen = seen

    def __del__(self) -> None:
        self._seen.append(_STARTING.locked())  # Private
