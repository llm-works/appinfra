# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service errors."""

from __future__ import annotations

import pickle
from typing import Any

from ..errors import InfraError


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


class SetupError(Error):
    """A service's setup() failed: the service never ran."""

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


class NotReadyError(Error):
    """A service will not be ready: its task ended before it was, or is being
    stopped. Its subclasses say why, where the task's own error does not."""

    def __init__(self, name: str) -> None:
        self.service_name = name
        super().__init__(f"{name}: ended before it was ready")


class StartTimeoutError(NotReadyError, TimeoutError):
    """A service was not ready within its start timeout; it is stopped."""

    def __init__(self, name: str, timeout: float) -> None:
        self.service_name = name
        self.timeout = timeout
        Error.__init__(self, f"{name}: not ready within {timeout}s")


class DependencyCycleError(NotReadyError):
    """A service's depends_on closes a cycle among the services of its
    Services: its readiness fails with this error, and its task is stopped
    before its setup()."""

    def __init__(self, cycle: list[str]) -> None:
        self.service_name = cycle[0]
        self.cycle = cycle
        Error.__init__(self, f"{cycle[0]}: dependency cycle: {' -> '.join(cycle)}")


class DependencyError(NotReadyError):
    """A service its depends_on names ended, or was refused, while the service
    waited on it: its readiness fails with this error, caused by how that one
    ended, and its task is stopped before its setup()."""

    def __init__(self, name: str, dependency: str) -> None:
        self.service_name = name
        self.dependency = dependency
        Error.__init__(self, f"{name}: not started: dependency {dependency} ended")


class DuplicateServiceError(NotReadyError):
    """A service was spawned under a name another service of the same Services
    holds: its readiness fails with this error, and its task is stopped before
    its setup()."""

    def __init__(self, name: str) -> None:
        self.service_name = name
        Error.__init__(self, f"{name}: a service of that name is running")
