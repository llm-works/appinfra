# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""How long a cancel gives a task, and what it gives what the task owns."""

from __future__ import annotations

import dataclasses
import math
import pickle
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class TimeoutPolicy(ABC):
    """A cancel's timeout: seconds a task has to end before it is killed,
    math.inf for no kill; next() is what the tasks of its scopes get.

    Raises:
        ValueError: For a timeout that is not a number of seconds, 0 or more.
    """

    timeout: float

    def __post_init__(self) -> None:
        if isinstance(self.timeout, bool) or not 0 <= self.timeout <= math.inf:
            raise ValueError(
                f"a timeout must be a number of seconds, 0 or more, not {self.timeout!r}"
            )

    @abstractmethod
    def next(self) -> TimeoutPolicy:
        """The policy one level down: for the tasks of the scopes it owns."""

    def left(self, seconds: float) -> TimeoutPolicy:
        """This policy with *seconds*, none below 0, as its timeout: what is
        left of it, as a cancel sends it to another process."""
        return dataclasses.replace(self, timeout=max(0.0, seconds))


@dataclass(frozen=True)
class Flat(TimeoutPolicy):
    """Every level gets the same timeout."""

    def next(self) -> Flat:
        """This policy itself."""
        return self


@dataclass(frozen=True)
class Reduced(TimeoutPolicy):
    """Each level down gets *share* of the timeout, so a task keeps the rest
    for itself after what it owns has ended; the default policy.

    Raises:
        ValueError: Also for a share outside (0, 1].
    """

    share: float = 0.7

    def __post_init__(self) -> None:
        super().__post_init__()
        if isinstance(self.share, bool) or not 0 < self.share <= 1:
            raise ValueError(f"share must be in (0, 1], not {self.share!r}")

    def next(self) -> Reduced:
        """*share* of the timeout, as Reduced."""
        return dataclasses.replace(self, timeout=self.timeout * self.share)


def checked(
    timeout: float | TimeoutPolicy | None,
) -> float | TimeoutPolicy | None:
    """*timeout* as given, a cancel() argument.

    Raises:
        ValueError: For seconds that are not a number, 0 or more.
        TypeError: For a policy that does not pickle: it could not cross to
            the processes a cancel reaches.
    """
    if isinstance(timeout, TimeoutPolicy):
        try:
            pickle.dumps(timeout)
        except Exception as e:
            raise TypeError(f"timeout policy does not pickle: {timeout!r}") from e
    elif timeout is not None:
        Reduced(timeout)  # validates
    return timeout


def policy_of(
    timeout: float | TimeoutPolicy | None, default: TimeoutPolicy
) -> TimeoutPolicy:
    """The policy a cancel() argument gives: *default* for None, Reduced of
    the seconds, a policy as it is; refused as checked() refuses one."""
    if timeout is None:
        return default
    if isinstance(timeout, TimeoutPolicy):
        checked(timeout)
        return timeout
    return Reduced(timeout)
