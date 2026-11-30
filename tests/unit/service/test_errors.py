# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service errors cross process boundaries: an isolated service's process
reports its errors to the parent pickled."""

import pickle

import pytest

from appinfra.service import (
    ChildFailedError,
    CycleError,
    DependencyFailedError,
    DependencyNotRunningError,
    HealthTimeoutError,
    InvalidTransitionError,
    RunError,
    SetupError,
    State,
)

ERRORS = [
    SetupError("svc", "no database"),
    RunError("svc", "exited during startup"),
    HealthTimeoutError("svc", 1.5),
    DependencyFailedError("api", "db"),
    DependencyNotRunningError("api", "db"),
    InvalidTransitionError("svc", State.CREATED, State.RUNNING),
    CycleError(["a", "b"]),
    ChildFailedError("parent", "kid", None),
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


def test_a_child_failure_keeps_the_childs_error() -> None:
    """The child's error comes back as an equal copy: exceptions compare by
    identity, so its type and args are checked."""
    copy = pickle.loads(pickle.dumps(ChildFailedError("p", "kid", RuntimeError("x"))))
    assert copy.child == "kid"
    assert type(copy.error) is RuntimeError
    assert copy.error.args == ("x",)
    assert copy.__cause__ is copy.error


def test_a_child_failure_without_an_error_has_no_cause() -> None:
    copy = pickle.loads(pickle.dumps(ChildFailedError("p", "kid", None)))
    assert copy.error is None
    assert copy.__cause__ is None
