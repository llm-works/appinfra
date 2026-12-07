# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service state, and the verdict on a service's start or end."""

from __future__ import annotations

from enum import Enum
from typing import Any


class State(Enum):
    """Service lifecycle states; STOPPED, FAILED, DONE and ABANDONED are final."""

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"
    DONE = "done"
    ABANDONED = "abandoned"


class Verdict:
    """How a service came up or left: its state then, and what its run returned
    or failed with. What its ``healthy`` and ``over`` promises are settled with."""

    __slots__ = ("_traceback", "error", "result", "state")

    def __init__(self, state: State, result: Any, error: BaseException | None) -> None:
        """The verdict on a service, in *state* then."""
        self.state = state
        self.result = result
        self.error = error
        # As it is now: each raise starts from there, where raising the one
        # object again and again would grow it
        self._traceback = None if error is None else error.__traceback__

    def outcome(self) -> Any:
        """What the run returned; or raise what the service failed with."""
        if self.error is not None:
            raise self.error.with_traceback(self._traceback)
        return self.result

    def __reduce__(self) -> tuple[Any, ...]:
        """Cross to another process without the traceback, which does not pickle."""
        return (Verdict, (self.state, self.result, self.error))
