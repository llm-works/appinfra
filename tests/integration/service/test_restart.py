# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services in processes of their own, restarted by their Services as their
policies say, on a runtime without a spawner."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, ProcessExitError, Runtime, Target
from appinfra.service import Config, NotReadyError, RestartPolicy, Services
from tests.helpers.lg import quiet_lg
from tests.helpers.service import DUE, Crashes, CrashesAlone

NOW = RestartPolicy(delay=0.0)
ISOLATED = Target.ISOLATED


@pytest.fixture
def lg() -> Logger:
    return quiet_lg()


@pytest.fixture
def services(lg: Logger) -> Iterator[Services]:
    with Runtime(lg) as rt:
        services = Services.start(rt, Config(target=Target.LOCAL, stop_timeout=DUE))
        yield services
        assert services.cancel().join(DUE)


@pytest.fixture
def steps() -> Chan[int]:
    return Chan(None)


@pytest.fixture
def go() -> Chan[str]:
    return Chan(None)


def test_a_service_runs_in_a_process_of_its_own(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    task = services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED)
    go.send("ready")
    task.wait_ready(DUE)
    assert steps.recv(timeout=DUE) != os.getpid()


def test_a_run_that_dies_runs_again_under_its_name(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    first = services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED, restart=NOW)
    go.send("ready")
    assert services.wait_ready("api", DUE) is first
    pid = steps.recv(timeout=DUE)
    go.send("die")
    second = services.current("api", after=first, timeout=DUE)
    assert second is not None and second is not first
    assert steps.recv(timeout=DUE) not in (pid, os.getpid())
    go.send("ready")
    assert services.wait_ready("api", DUE) is second
    with pytest.raises(ProcessExitError):
        first.wait(0)


def test_a_run_never_ready_is_restarted_too(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    first = services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED, restart=NOW)
    steps.recv(timeout=DUE)
    go.send("die")  # before it was ever ready
    steps.recv(timeout=DUE)  # the next run
    go.send("ready")
    assert services.wait_ready("api", DUE) is not first


def test_past_the_limit_it_is_not_ready(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    once = RestartPolicy(delay=0.0, max_restarts=1)
    services.spawn(Crashes(lg, "api", steps, go), target=ISOLATED, restart=once)
    for _ in range(2):
        steps.recv(timeout=DUE)
        go.send("die")
    with pytest.raises(NotReadyError) as raised:
        services.wait_ready("api", DUE)
    assert isinstance(raised.value.__cause__, ProcessExitError)
    assert services.current("api", timeout=DUE) is None


def test_a_service_s_class_can_give_its_target_and_restarts(
    services: Services, lg: Logger, steps: Chan[int], go: Chan[str]
) -> None:
    first = services.spawn(CrashesAlone(lg, "api", steps, go))
    pid = steps.recv(timeout=DUE)
    assert pid != os.getpid()
    go.send("die")
    assert steps.recv(timeout=DUE) not in (pid, os.getpid())
    assert services.current("api", after=first, timeout=DUE) is not None
