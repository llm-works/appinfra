# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service errors cross process boundaries: a service in a Scheduler worker
ends with its error pickled back to the manager's process."""

import pickle
import threading
from collections.abc import Callable

import pytest

from appinfra.service import (
    CycleError,
    DependencyNotRunningError,
    HealthCheckError,
    HealthTimeoutError,
    NotStartedError,
    RunError,
    SetupError,
    State,
)
from appinfra.service.state import Verdict
from appinfra.service.verdicts import startup_error

ERRORS = [
    SetupError("svc", "no database"),
    RunError("svc", "exited during startup"),
    HealthCheckError("svc", OSError("probe down")),
    HealthTimeoutError("svc", 1.5),
    DependencyNotRunningError("api", "db"),
    NotStartedError("svc"),
    CycleError(["a", "b"]),
]


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
def test_an_error_survives_pickling(error: Exception) -> None:
    """Its type, message and attributes come back as they were."""
    copy = pickle.loads(pickle.dumps(error))

    assert type(copy) is type(error)
    assert str(copy) == str(error)
    assert vars(copy).keys() == vars(error).keys()
    for name, value in vars(error).items():
        assert getattr(copy, name) == value


def test_its_cause_survives_pickling() -> None:
    """The one given with ``from``, and the one it wraps."""
    run = RunError("svc", "exited")
    run.__cause__ = OSError("no disk")
    for error in (run, HealthCheckError("svc", OSError("no disk"))):
        copy = pickle.loads(pickle.dumps(error))
        assert isinstance(copy.__cause__, OSError)
        assert copy.__cause__.args == ("no disk",)


class HoldsALockError(Exception):
    """An error that cannot be pickled."""

    def __init__(self) -> None:
        super().__init__("held")
        self.lock = threading.Lock()


class TwoArgumentsError(Exception):
    """An error that is pickled, and cannot be unpickled."""

    def __init__(self, what: str, why: str) -> None:
        super().__init__(f"{what}: {why}")


@pytest.mark.parametrize("cause", [HoldsALockError(), TwoArgumentsError("a", "b")])
def test_a_cause_that_cannot_cross_is_left_behind(cause: Exception) -> None:
    """The error itself crosses all the same."""
    copy = pickle.loads(pickle.dumps(HealthCheckError("svc", cause)))

    assert type(copy) is HealthCheckError
    assert str(copy) == f"svc: health check failed: {cause}"
    assert copy.__cause__ is None


class UnprintableError(Exception):
    """An error whose message cannot be read."""

    def __str__(self) -> str:
        raise ValueError("no message")


@pytest.mark.parametrize(
    "wrap",
    [
        lambda error: SetupError.of("svc", error),
        lambda error: HealthCheckError("svc", error),
        lambda error: startup_error("svc", Verdict(State.FAILED, None, error)),
    ],
    ids=["setup", "health", "startup"],
)
def test_an_error_that_does_not_print_is_named_by_its_type(
    wrap: Callable[[Exception], BaseException],
) -> None:
    """What a service raised is put in a message, whatever its __str__ does."""
    assert str(wrap(UnprintableError())).endswith(": UnprintableError")


@pytest.mark.parametrize("name", ["NotRunningError", "StoppedError"])
def test_a_runtime_error_services_raise_is_exported_with_them(name: str) -> None:
    """Caught by service code without reaching into appinfra.runtime."""
    import appinfra.runtime
    import appinfra.service

    assert getattr(appinfra.service, name) is getattr(appinfra.runtime, name)
    assert name in appinfra.service.__all__
