# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services on a Scheduler with fewer workers than services, as on a machine of
few cores: a service on a thread waits for a worker, async ones share one."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from appinfra.log import Logger
from appinfra.runtime import Runtime, Scheduler, SchedulerPolicy, StoppedError
from appinfra.service import NotStartedError, Services, State, WorkerHooks
from tests.helpers.service.probes import DUE, AsyncProbe, Probe


@pytest.fixture
def one_worker(lg: Logger) -> Iterator[Services]:
    """Services on a Scheduler of one worker: one thread service at a time."""
    with Runtime(lg) as rt:
        on = Scheduler(rt, SchedulerPolicy(max_workers=1), hooks=WorkerHooks())
        with Services(lg, rt, on=on, stop_timeout=DUE) as services:
            yield services


class TestOneWorker:
    def test_a_service_waiting_for_a_worker_starts_once_one_is_free(
        self, one_worker, lg
    ):
        """The second thread service is not up while the first holds the
        worker: healthy() says it has not started. It runs once the first left."""
        first = one_worker.spawn(Probe(lg, "first", park=True))
        first.healthy(DUE)
        second = one_worker.spawn(Probe(lg, "second", park=True))
        with pytest.raises(NotStartedError, match="second: not started"):
            second.healthy(timeout=0)
        first.stop(DUE)
        assert second.healthy(DUE) == State.RUNNING

    def test_async_services_share_the_worker_with_a_thread_one(self, one_worker, lg):
        """A thread service holds the worker's one sync slot; async services
        run beside it, a dependent of theirs too."""
        handles = [
            one_worker.spawn(Probe(lg, "api", park=True, deps=("db", "cache"))),
            one_worker.spawn(AsyncProbe(lg, "db", park=True)),
            one_worker.spawn(AsyncProbe(lg, "cache", park=True)),
            one_worker.spawn(AsyncProbe(lg, "feed", park=True, deps=("api",))),
        ]
        one_worker.healthy(*handles, timeout=DUE)
        assert all(handle.state == State.RUNNING for handle in handles)

    def test_close_stops_a_service_still_waiting_for_a_worker(self, one_worker, lg):
        """It never ran: it leaves STOPPED, and the one holding the worker
        is stopped as any other."""
        first = one_worker.spawn(Probe(lg, "first", park=True))
        first.healthy(DUE)
        second = one_worker.spawn(Probe(lg, "second", park=True))
        one_worker.close()
        assert (first.state, second.state) == (State.STOPPED, State.STOPPED)
        with pytest.raises(StoppedError):
            second.result(DUE)

    def test_a_dependent_waits_for_the_worker_its_dependency_holds(
        self, one_worker, lg
    ):
        """Both on threads: the dependent's dependency runs, so it is launched,
        and waits for the worker; healthy() names that, not the dependency."""
        db = one_worker.spawn(Probe(lg, "db", park=True))
        api = one_worker.spawn(Probe(lg, "api", park=True, deps=("db",)))
        db.healthy(DUE)
        with pytest.raises(NotStartedError):
            api.healthy(timeout=0)

    @pytest.mark.parametrize("probe", [Probe, AsyncProbe], ids=["thread", "async"])
    def test_a_waiting_service_leaves_the_one_slot_to_its_dependency(self, lg, probe):
        """Spawned before it, the dependent would hold the slot and wait for
        good: its dependency could not run."""
        policy = SchedulerPolicy(max_workers=1, sync_slots=1, async_slots=1)
        with Runtime(lg) as rt:
            on = Scheduler(rt, policy, hooks=WorkerHooks())
            with Services(lg, rt, on=on, stop_timeout=DUE) as services:
                services.spawn(probe(lg, "api", park=True, deps=("db",)))
                db = services.spawn(probe(lg, "db", park=True))
                assert db.healthy(DUE) == State.RUNNING
