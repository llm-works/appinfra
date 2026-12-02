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


# Valid state transitions
TRANSITIONS: dict[State, set[State]] = {
    # STOPPED: stopped before it started, waiting for its dependencies
    State.CREATED: {State.INITD, State.FAILED, State.DONE, State.STOPPED},
    State.INITD: {State.STARTING, State.DONE},
    State.STARTING: {State.RUNNING, State.FAILED, State.STOPPING, State.DONE},
    State.RUNNING: {State.IDLE, State.STOPPING, State.FAILED, State.DONE},
    State.IDLE: {State.RUNNING, State.STOPPING, State.FAILED},
    State.STOPPING: {State.STOPPED, State.FAILED, State.DONE},
    # FAILED: a start whose setup() fails, as from CREATED
    State.STOPPED: {State.INITD, State.STARTING, State.FAILED, State.DONE},
    State.FAILED: {
        State.INITD,
        State.STARTING,
        State.STOPPING,
        State.STOPPED,
        State.DONE,
    },
    State.DONE: set(),  # Terminal state
}

# Hook signature: (service_name, from_state, to_state) -> None
StateHook = Callable[[str, State, State], None]


@dataclass(frozen=True)
class RestartPolicy:
    """How a Restarter restarts a failed service. Frozen; derive a variant
    with dataclasses.replace().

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
