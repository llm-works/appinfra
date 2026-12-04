# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service state and restart policy."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum


class State(Enum):
    """Service lifecycle states."""

    CREATED = "created"
    INITD = "initd"
    STARTING = "starting"
    RUNNING = "running"
    IDLE = "idle"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"
    DONE = "done"
    LOST = "lost"


# Valid state transitions
TRANSITIONS: dict[State, set[State]] = {
    # STOPPED: stopped before it started, waiting for its dependencies
    # LOST, from any state its thread can be in: still running after its stop,
    # it was left to itself
    State.CREATED: {State.INITD, State.FAILED, State.DONE, State.STOPPED, State.LOST},
    State.INITD: {State.STARTING, State.DONE, State.LOST},
    State.STARTING: {
        State.RUNNING,
        State.FAILED,
        State.STOPPING,
        State.DONE,
        State.LOST,
    },
    State.RUNNING: {
        State.IDLE,
        State.STOPPING,
        State.FAILED,
        State.DONE,
        State.LOST,
    },
    State.IDLE: {State.RUNNING, State.STOPPING, State.FAILED, State.LOST},
    State.STOPPING: {State.STOPPED, State.FAILED, State.DONE, State.LOST},
    # Terminal: a restart is a new runner
    State.STOPPED: set(),
    State.FAILED: set(),
    State.DONE: set(),
    State.LOST: set(),
}

# Hook signature: (service_name, from_state, to_state) -> None
StateHook = Callable[[str, State, State], None]


@dataclass(frozen=True)
class RestartPolicy:
    """How a Restarter restarts a failed service.

    Attributes:
        max_retries: Restart attempts after a failure, counted again once one
            reaches RUNNING.
        backoff: Seconds before the first attempt.
        backoff_multiplier: What each further attempt's wait is multiplied by.
        max_backoff: The longest wait before an attempt.
        restart_on_failure: Whether to restart at all.
    """

    max_retries: int = 3
    backoff: float = 1.0
    backoff_multiplier: float = 2.0
    max_backoff: float = 60.0
    restart_on_failure: bool = True
