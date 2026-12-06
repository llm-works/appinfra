# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Fixtures of the service tests: a logger, and Services on each spawner."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, Runtime, Scheduler
from appinfra.service import Services, WorkerHooks
from tests.helpers.lg import quiet_lg
from tests.helpers.service.probes import DUE


@pytest.fixture
def lg() -> Logger:
    """A real logger, which a worker process can carry."""
    return quiet_lg()


@pytest.fixture(params=["runtime", "scheduler"])
def services(request: pytest.FixtureRequest, lg: Logger) -> Iterator[Services]:
    """Services on the runtime itself, or on a Scheduler's workers."""
    with Runtime(lg) as rt:
        on = rt if request.param == "runtime" else Scheduler(rt, hooks=WorkerHooks())
        with Services(lg, rt, on=on, stop_timeout=DUE) as services:
            yield services


@pytest.fixture
def log() -> Chan[str]:
    """The Chan the services report on."""
    return Chan(None)
