# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service errors."""

from __future__ import annotations

import pickle
from typing import Any

from appinfra.errors import InfraError


class Error(InfraError):
    """Base error for service operations; pickles with its attributes, and with
    its cause if that can be pickled."""

    def __reduce__(self) -> tuple[Any, ...]:
        cause = _portable(self.__cause__)
        return (_restore, (type(self), self.args, self.__dict__, cause))


def _restore(
    cls: type[Error],
    args: tuple[Any, ...],
    state: dict[str, Any],
    cause: BaseException | None,
) -> Error:
    """Rebuild a pickled Error of type *cls* from its *args*, *state* and *cause*."""
    error = cls.__new__(cls)
    Exception.__init__(error, *args)
    error.__dict__.update(state)
    if cause is not None:  # None, too, would hide the context it is raised in
        error.__cause__ = cause
    return error


def _portable(cause: BaseException | None) -> BaseException | None:
    """*cause*, or None if it cannot cross to another process: it is a service's
    own, and would take the error it caused down with it."""
    try:
        pickle.loads(pickle.dumps(cause))
    except Exception:
        return None
    return cause


def message_of(error: BaseException) -> str:
    """*error*'s message; its type's name if it cannot say, its __str__ raising."""
    try:
        return str(error)
    except Exception:
        return type(error).__name__


class CycleError(Error):
    """Dependency cycle detected in service graph."""

    def __init__(self, cycle: list[str]) -> None:
        self.cycle = cycle
        path = " → ".join(cycle + [cycle[0]])
        super().__init__(f"Dependency cycle detected: {path}")


class SetupError(Error):
    """Service setup() failed."""

    def __init__(self, name: str, message: str) -> None:
        self.service_name = name
        super().__init__(f"{name}: setup failed: {message}")

    @classmethod
    def of(cls, name: str, error: BaseException) -> SetupError:
        """Return *error* if it is a SetupError, else one for *name* caused by it."""
        if isinstance(error, SetupError):
            return error
        wrapped = cls(name, message_of(error))
        wrapped.__cause__ = error
        return wrapped


class RunError(Error):
    """Service run() failed."""

    def __init__(self, name: str, message: str) -> None:
        self.service_name = name
        super().__init__(f"{name}: {message}")


class HealthCheckError(RunError):
    """A service's is_healthy() raised: the service is stopped, and fails
    with this."""

    def __init__(self, name: str, error: BaseException) -> None:
        super().__init__(name, f"health check failed: {message_of(error)}")
        self.__cause__ = error


class HealthTimeoutError(Error, TimeoutError):
    """Service health check timed out."""

    def __init__(self, name: str, timeout: float) -> None:
        self.service_name = name
        self.timeout = timeout
        super().__init__(f"{name}: health check timed out after {timeout}s")


class NotStartedError(Error, TimeoutError):
    """A service had not started when the wait for it ended: its spawner has
    not run its task yet (on a Scheduler, no worker had a free slot for it),
    or its setup() has not returned."""

    def __init__(self, name: str) -> None:
        self.service_name = name
        super().__init__(f"{name}: not started")


class DependencyNotRunningError(Error, TimeoutError):
    """A service still waited for a dependency to run when the wait for it ended."""

    def __init__(self, name: str, dependency: str) -> None:
        self.name = name
        self.dependency = dependency
        super().__init__(f"{name}: dependency '{dependency}' is not running")
