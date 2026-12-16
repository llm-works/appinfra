# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""RestartPolicy, and the restarts a Services' manager has counted and due."""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class RestartPolicy:
    """When a Services runs a service again after its run ended; see
    docs/api/service.md, Restarts."""

    on: Literal["failure", "always"] = "failure"
    """"failure": after a run failed or was not ready in time; "always": after
    a clean end too."""

    max_restarts: int = 3
    """Restarts counted at most, 0 for no limit."""

    window: float | None = None
    """None: restarts in a row are counted, again from 0 once a run is ready;
    seconds: those within the last *window* seconds."""

    delay: float = 1.0
    """Seconds from an end to the first restart counted."""

    backoff: float = 2.0
    """What the delay is multiplied by for each further restart counted."""

    max_delay: float = 60.0
    """Seconds the delay grows to at most."""

    def __post_init__(self) -> None:
        if self.on not in ("failure", "always"):
            raise ValueError(f"on must be 'failure' or 'always', got {self.on!r}")
        if self.max_restarts < 0 or self.delay < 0 or self.backoff < 1:
            raise ValueError(f"invalid restart policy: {self!r}")
        if self.window is not None and self.window <= 0:
            raise ValueError(f"window must be > 0, got {self.window!r}")
        if self.max_delay < self.delay:
            raise ValueError(f"max_delay below delay: {self!r}")

    def delay_of(self, restart: int) -> float:
        """Seconds before restart number *restart* counted, from 1."""
        return min(self.delay * self.backoff ** (restart - 1), self.max_delay)


class Restarts:
    """The restarts of a Services' services, by name: those counted, and
    those wanted, each due once its delay has passed."""

    def __init__(self) -> None:
        self._counted: dict[str, deque[float]] = {}  # per name, when each was
        self._wanted: dict[str, RestartPolicy] = {}  # due once expire() times it
        self._due: list[tuple[float, str]] = []  # a heap of (time, name)
        self._at: dict[str, float] = {}  # when each restart timed is due

    def want(self, name: str, policy: RestartPolicy) -> None:
        """A run of *name* ended and the policy restarts it: due() times it."""
        self._wanted[name] = policy

    def pending(self, name: str) -> bool:
        """True if a restart of *name* is wanted or due."""
        return name in self._wanted or name in self._at

    def time(self, now: float) -> list[str]:
        """Count each restart wanted at *now*, due once its delay has passed;
        the names whose restart the limit refused."""
        refused = []
        for name, policy in self._wanted.items():
            counted = self._counted.setdefault(name, deque())
            if policy.window is not None:
                while counted and counted[0] <= now - policy.window:
                    counted.popleft()
            if policy.max_restarts and len(counted) >= policy.max_restarts:
                refused.append(name)
                continue
            counted.append(now)
            at = now + policy.delay_of(len(counted))
            self._at[name] = at
            heapq.heappush(self._due, (at, name))
        self._wanted.clear()
        return refused

    def due(self, now: float) -> list[str]:
        """Take the names whose restart is due at *now*."""
        names = []
        while self._due and self._due[0][0] <= now:
            at, name = heapq.heappop(self._due)
            if self._at.get(name) == at:
                del self._at[name]
                names.append(name)
        return names

    def next_due(self) -> float | None:
        """When the next restart is due, if any."""
        while self._due and self._at.get(self._due[0][1]) != self._due[0][0]:
            heapq.heappop(self._due)  # cancelled
        return self._due[0][0] if self._due else None

    def ready(self, name: str, policy: RestartPolicy) -> None:
        """A run of *name* is ready: restarts in a row count from 0 again."""
        if policy.window is None:
            self._counted.pop(name, None)

    def cancel(self) -> list[str]:
        """Restart none of those wanted or due; their names."""
        names = [*self._wanted, *self._at]
        self._wanted.clear()
        self._at.clear()
        self._due.clear()
        return names
