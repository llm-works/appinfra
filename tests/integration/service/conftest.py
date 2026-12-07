# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Fixtures of the service tests: a logger, and Services on each spawner."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, Runtime, Scheduler, SchedulerPolicy
from appinfra.service import Services, WorkerHooks
from tests.helpers.lg import quiet_lg
from tests.helpers.service.probes import DUE

# A service on a thread holds its worker's one sync slot for as long as it
# runs, and the default policy has a worker per core but one: a test's services
# would wait for a worker on a small machine. The most a test runs at once is 4
_ROOMY = SchedulerPolicy(max_workers=4)
_HOOKS = WorkerHooks()


@pytest.fixture
def lg() -> Logger:
    """A real logger, which a worker process can carry."""
    return quiet_lg()


@pytest.fixture(params=["runtime", "scheduler"])
def services(request: pytest.FixtureRequest, lg: Logger) -> Iterator[Services]:
    """Services on the runtime itself, or on a Scheduler's workers."""
    with Runtime(lg) as rt:
        on = rt if request.param == "runtime" else Scheduler(rt, _ROOMY, hooks=_HOOKS)
        with Services(lg, rt, on=on, stop_timeout=DUE) as services:
            yield services


@pytest.fixture
def log() -> Chan[str]:
    """The Chan the services report on."""
    return Chan(None)
