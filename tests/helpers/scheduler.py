# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler whose workers get ready only once a test says so."""

import functools
from typing import Any

from appinfra.runtime import Chan, Runtime, Scheduler, SchedulerPolicy, TaskKind
from appinfra.runtime.scheduler.worker import work

# Seconds a worker waits to be let go: the failure path
_DUE = 30.0


def held_work(gate: Chan[None], *args: Any) -> None:
    """A worker that starts serving, and so gets ready, once a value comes on
    *gate*."""
    gate.recv(timeout=_DUE)
    work(*args)


class HeldWorkers(Scheduler):
    """Workers ready only once a value comes on *gate*, one each."""

    def __init__(
        self,
        rt: Runtime,
        policy: SchedulerPolicy,
        gate: Chan[None],
        kind: TaskKind = TaskKind.LOOP,
    ) -> None:
        # Private: the call each worker runs; set before the first can start
        self._worker = functools.partial(held_work, gate)
        super().__init__(rt, policy, kind=kind)
