# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service errors cross process boundaries: a service in a Scheduler worker
ends with its error pickled back to the process that spawned it."""

import pickle
import threading

import pytest

from appinfra.service import (
    DependencyCycleError,
    DuplicateServiceError,
    NotReadyError,
    SetupError,
    StartTimeoutError,
)

ERRORS = [
    SetupError("svc", "no database"),
    StartTimeoutError("svc", 1.5),
    NotReadyError("svc"),
    DuplicateServiceError("svc"),
    DependencyCycleError(["a", "b", "a"]),
]


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
def test_an_error_survives_pickling(error: Exception) -> None:
    """Its type, message and attributes come back as they were."""
    copy = pickle.loads(pickle.dumps(error))

    assert type(copy) is type(error)
    assert str(copy) == str(error)
    assert vars(copy) == vars(error)


def test_its_cause_survives_pickling() -> None:
    copy = pickle.loads(pickle.dumps(SetupError.of("svc", OSError("no disk"))))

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
    copy = pickle.loads(pickle.dumps(SetupError.of("svc", cause)))

    assert type(copy) is SetupError
    assert str(copy) == f"svc: setup failed: {cause}"
    assert copy.__cause__ is None


class UnprintableError(Exception):
    """An error whose message cannot be read."""

    def __str__(self) -> str:
        raise ValueError("no message")


def test_an_error_that_does_not_print_is_named_by_its_type() -> None:
    assert str(SetupError.of("svc", UnprintableError())).endswith(": UnprintableError")


def test_a_setup_error_is_not_wrapped_again() -> None:
    error = SetupError("svc", "no database")
    assert SetupError.of("svc", error) is error


@pytest.mark.parametrize(
    "error",
    [
        DuplicateServiceError("svc"),
        StartTimeoutError("svc", 1.5),
        DependencyCycleError(["a", "a"]),
    ],
    ids=lambda e: type(e).__name__,
)
def test_each_way_a_start_fails_is_not_ready(error: Exception) -> None:
    """One except clause for "it will not be ready"; each keeps its message."""
    message = str(error)
    with pytest.raises(NotReadyError, match=message):
        raise error


def test_a_start_timeout_is_a_timeout() -> None:
    assert isinstance(StartTimeoutError("svc", 1.5), TimeoutError)
