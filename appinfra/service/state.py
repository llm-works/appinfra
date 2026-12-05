# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service state."""

from __future__ import annotations

from enum import Enum


class State(Enum):
    """Service lifecycle states; STOPPED, FAILED, DONE and LOST are final."""

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"
    DONE = "done"
    LOST = "lost"
