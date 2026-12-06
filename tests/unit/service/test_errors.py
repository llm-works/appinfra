# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Service errors cross process boundaries: a service in a Scheduler worker
ends with its error pickled back to the manager's process."""

import pickle

import pytest

from appinfra.service import (
    CycleError,
    DependencyNotRunningError,
    HealthCheckError,
    HealthTimeoutError,
    NotStartedError,
    RunError,
    SetupError,
)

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


def test_the_runtime_refusal_is_the_task_runtimes_own() -> None:
    """spawn() on a service runtime not running raises it: caught by service
    code without reaching into appinfra.runtime."""
    import appinfra.runtime
    import appinfra.service

    assert appinfra.service.NotRunningError is appinfra.runtime.NotRunningError
    assert "NotRunningError" in appinfra.service.__all__
