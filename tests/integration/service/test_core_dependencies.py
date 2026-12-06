# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Dependencies and names: who waits for whom, what a dependency's failure or
a name's reuse means, and a spawner that refuses a launch."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from appinfra.log import Logger
from appinfra.runtime import Chan, Runtime, Task, TaskDone
from appinfra.service import Services, State
from appinfra.service.errors import CycleError, DependencyNotRunningError, SetupError
from tests.helpers.service.probes import DUE, Probe, drain


class TestDependencyFailures:
    def test_a_waiter_outlasts_a_dependency_that_cannot_start(self, services, lg):
        """It waits on, and a new service of that name releases it."""
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",)))
        broken = services.spawn(Probe(lg, "db", setup_error=OSError("no disk")))
        with pytest.raises(SetupError):
            broken.healthy(DUE)
        with pytest.raises(DependencyNotRunningError):
            api.healthy(0)
        services.spawn(Probe(lg, "db", park=True))
        assert api.healthy(DUE) == State.RUNNING

    def test_a_dependent_starts_once_all_its_dependencies_run(self, services, lg, log):
        """Spawned first, it sets up only after each of them did."""
        services.spawn(Probe(lg, "d", park=True, deps=("b", "c"), steps=log))
        for name in ("b", "c"):
            services.spawn(Probe(lg, name, park=True, steps=log))
        setups = [line for line in drain(log, 6) if line.endswith("setup")]
        assert setups[-1] == "d setup" and len(setups) == 3


class TestNames:
    def test_a_name_that_left_is_free_again(self, services, lg):
        """The new service has its own outcome, not the old one's."""
        first = services.spawn(Probe(lg, "a", value=ValueError("boom")))
        with pytest.raises(ValueError):
            first.result(DUE)
        second = services.spawn(Probe(lg, "a", value=1))
        assert second.result(DUE) == 1
        with pytest.raises(ValueError):
            first.result(DUE)

    def test_a_stopped_service_runs_again_and_its_old_handle_spares_it(
        self, services, lg
    ):
        """A late stop() through the first run's handle stops nothing."""
        probe = Probe(lg, "a", park=True)
        first = services.spawn(probe)
        first.healthy(DUE)
        first.stop(DUE)
        second = services.spawn(probe)
        second.healthy(DUE)
        first.stop(DUE)  # has left: returns at once
        assert second.state == State.RUNNING


class TestCycles:
    def test_a_service_depending_on_itself_is_refused(self, services, lg):
        with pytest.raises(CycleError, match="a → a"):
            services.spawn(Probe(lg, "a", deps=("a",)))

    def test_the_spawn_closing_a_longer_cycle_is_refused(self, services, lg):
        services.spawn(Probe(lg, "a", park=True, deps=("b",)))
        services.spawn(Probe(lg, "b", park=True, deps=("c",)))
        with pytest.raises(CycleError, match="c → a → b → c"):
            services.spawn(Probe(lg, "c", park=True, deps=("a",)))

    def test_a_diamond_is_no_cycle(self, services, lg):
        """d needs b and c, which both need a: all four run."""
        handles = [
            services.spawn(Probe(lg, "d", park=True, deps=("b", "c"))),
            services.spawn(Probe(lg, "b", park=True, deps=("a",))),
            services.spawn(Probe(lg, "c", park=True, deps=("a",))),
            services.spawn(Probe(lg, "a", park=True)),
        ]
        services.healthy(*handles, timeout=DUE)
        assert all(handle.state == State.RUNNING for handle in handles)


class TestClose:
    def test_a_service_still_waiting_never_sets_up(self, services, lg, log):
        api = services.spawn(Probe(lg, "api", park=True, deps=("db",), steps=log))
        services.close()
        assert api.state == State.STOPPED
        with pytest.raises(TimeoutError):
            log.recv(timeout=0)  # no step: it never set up


class Picky:
    """A spawner refusing every service whose name starts with "bad"."""

    def __init__(self, rt: Runtime) -> None:
        self._rt = rt

    def spawn(
        self,
        fn: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        done: Chan[TaskDone] | None = None,
        process: bool = False,
        derive_lg: str | None = None,
    ) -> Task:
        if name is not None and name.startswith("bad"):
            raise RuntimeError("refused")
        return self._rt.spawn(
            fn, *args, name=name, done=done, process=process, derive_lg=derive_lg
        )


class TestRefusedLaunch:
    def test_a_refused_launch_fails_the_spawn_and_frees_the_name(self, lg: Logger):
        with (
            Runtime(lg) as rt,
            Services(lg, rt, on=Picky(rt), stop_timeout=DUE) as svcs,
        ):
            for _ in range(2):  # the second is refused by the spawner, not the name
                with pytest.raises(RuntimeError, match="refused"):
                    svcs.spawn(Probe(lg, "bad"))

    def test_a_waiter_whose_launch_is_refused_fails(self, lg: Logger):
        """Released once its dependency runs, it cannot start: FAILED."""
        with (
            Runtime(lg) as rt,
            Services(lg, rt, on=Picky(rt), stop_timeout=DUE) as svcs,
        ):
            bad = svcs.spawn(Probe(lg, "bad", park=True, deps=("db",)))
            svcs.spawn(Probe(lg, "db", park=True))
            with pytest.raises(RuntimeError, match="refused"):
                bad.result(DUE)
            assert bad.state == State.FAILED
