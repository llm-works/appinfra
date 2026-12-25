# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""RestartPolicy, and the restarts a Services' manager has counted and due."""

from __future__ import annotations

import heapq
import math
from collections import deque
from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

P = TypeVar("P")


@dataclass(frozen=True)
class RestartPolicy:
    """When a Services runs a service again after its run ended; see
    docs/api/service.md, Restarts."""

    on: Literal["failure", "always"] = "failure"
    """"failure": after a run failed; "always": after a clean end too."""

    max_restarts: int | None = 3
    """Restarts counted at most; None for no limit."""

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
        negative = self.max_restarts is not None and self.max_restarts < 0
        floats = (self.delay, self.backoff, self.max_delay, self.window or 1.0)
        if not all(math.isfinite(f) for f in floats):
            raise ValueError(f"restart policy not finite: {self!r}")
        if negative or self.delay < 0 or self.backoff < 1:
            raise ValueError(f"invalid restart policy: {self!r}")
        if self.window is not None and self.window <= 0:
            raise ValueError(f"window must be > 0, got {self.window!r}")
        if self.max_delay < self.delay:
            raise ValueError(f"max_delay below delay: {self!r}")

    def delay_of(self, restart: int) -> float:
        """Seconds before restart number *restart* counted, from 1."""
        if self.delay == 0:
            return 0.0
        # Past its steps the delay grows no more; a power past the largest
        # float gives max_delay, exact unless delay is near the smallest float
        grown = min(restart, _steps(self)) - 1
        try:
            return min(self.delay * self.backoff**grown, self.max_delay)
        except OverflowError:
            return self.max_delay


def _steps(policy: RestartPolicy) -> int:
    """Restarts counted until *policy*'s delay reaches its max_delay."""
    if policy.delay == 0 or policy.backoff == 1 or policy.delay >= policy.max_delay:
        return 1
    # A difference of logs: max_delay / delay can be past the largest float
    span = math.log(policy.max_delay) - math.log(policy.delay)
    return math.ceil(span / math.log(policy.backoff)) + 1


def counter(policy: RestartPolicy) -> deque[float]:
    """An empty count of restarts under *policy*: the times of as many as it needs."""
    limit = policy.max_restarts
    return deque(maxlen=_steps(policy) if limit is None else limit)


class Restarts(Generic[P]):
    """A Services' restarts by name, each with its count and payload: wanted,
    and when each is due."""

    def __init__(self) -> None:
        # Due once schedule() times it: the policy, count and payload of each
        self._wanted: dict[str, tuple[RestartPolicy, deque[float], P]] = {}
        self._due: list[tuple[float, str]] = []  # a heap of (time, name)
        self._at: dict[str, tuple[float, deque[float], P]] = {}  # each timed

    def want(
        self, name: str, policy: RestartPolicy, counted: deque[float], payload: P
    ) -> None:
        """A run of *name* ended and *policy* restarts it, *counted* the
        restarts before it: schedule() times it."""
        self._wanted[name] = (policy, counted, payload)

    def pending(self, name: str) -> bool:
        """True if a restart of *name* is wanted or due."""
        return name in self._wanted or name in self._at

    def schedule(self, now: float) -> list[tuple[str, P]]:
        """Count and time each restart wanted; those the limit refused."""
        refused = []
        for name, (policy, counted, payload) in self._wanted.items():
            if policy.window is not None:
                while counted and counted[0] <= now - policy.window:
                    counted.popleft()
            limit = policy.max_restarts
            if limit is not None and len(counted) >= limit:
                refused.append((name, payload))
                continue
            counted.append(now)
            at = now + policy.delay_of(len(counted))
            self._at[name] = (at, counted, payload)
            heapq.heappush(self._due, (at, name))
        self._wanted.clear()
        return refused

    def due(self, now: float) -> list[tuple[str, deque[float], P]]:
        """Take the restarts due at *now*, with their counts and payloads."""
        taken = []
        while self._due and self._due[0][0] <= now:
            at, name = heapq.heappop(self._due)
            entry = self._at.get(name)
            if entry is not None and entry[0] == at:
                del self._at[name]
                taken.append((name, entry[1], entry[2]))
        return taken

    def next_due(self) -> float | None:
        """When the next restart is due, if any."""
        while self._due:
            at, name = self._due[0]
            entry = self._at.get(name)
            if entry is not None and entry[0] == at:
                return at
            heapq.heappop(self._due)  # dropped
        return None

    def payload(self, name: str) -> P | None:
        """The payload of *name*'s restart, if one is wanted or due."""
        entry = self._wanted.get(name) or self._at.get(name)
        return None if entry is None else entry[2]

    def drop(self, name: str) -> P | None:
        """Restart *name* no more; its payload, if one was pending."""
        payload = self.payload(name)
        self._wanted.pop(name, None)
        self._at.pop(name, None)  # its heap entry is skipped from now on
        return payload

    def cancel(self) -> list[tuple[str, P]]:
        """Restart none of those wanted or due; their payloads, by name."""
        taken = [(name, entry[2]) for name, entry in self._wanted.items()]
        taken += [(name, entry[2]) for name, entry in self._at.items()]
        self._wanted.clear()
        self._at.clear()
        self._due.clear()
        return taken
