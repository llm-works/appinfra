# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The service objects with a run that has not ended, in this process: two
runs of one object would share its token and its state."""

from __future__ import annotations

import threading

from ..runtime import Task
from .base import Service

_LOCK = threading.Lock()
# Each service's latest task, until it ends. By id(), which stays the object's
# own while it is held here: a service's __eq__ and __hash__ are its own to define
_RUNS: dict[int, tuple[Service, Task]] = {}


def runs_as(service: Service, task: Task) -> None:
    """Remember *task* as the run of *service*, until it has ended."""
    with _LOCK:
        _RUNS[id(service)] = (service, task)
    task.on_end(lambda _: _forget(service, task))


def _forget(service: Service, task: Task) -> None:
    """*task* has ended: drop it, unless a later run took its place."""
    with _LOCK:
        entry = _RUNS.get(id(service))
        if entry is not None and entry[1] is task:
            del _RUNS[id(service)]


def still_runs(service: Service) -> ValueError | None:
    """Why *service* may not run again in this process: the task of an
    earlier run of it has not ended. None if it may."""
    with _LOCK:
        entry = _RUNS.get(id(service))
    if entry is None or not entry[1].alive():
        return None
    return ValueError(
        f"service '{service.name}' still runs: its earlier run has not ended"
    )


def count() -> int:
    """How many runs are remembered."""
    with _LOCK:
        return len(_RUNS)
