# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Factory's runtimes started: a Scheduler of their own for their
spawner, and the Schedulers and Pools made on them."""

from __future__ import annotations

import os
import threading

import pytest

from appinfra.runtime import Factory, Scheduler, Target, TaskKind
from tests.helpers.lg import quiet_lg

# Seconds a step expected now may take: the failure path, not a wait
DUE = 30.0

RUNTIMES = {
    "default": {"scheduler": {"max_workers": 1}},
    "threaded": {"scheduler": {"kind": "thread", "max_workers": 1}},
    "io": {"default_target": "local", "scheduler": {"max_workers": 1}},
    "pooled": {"pool": {"limit": 1}, "scheduler": {"max_workers": 1}},
}


class TestRuntime:
    def test_it_starts_with_a_scheduler_for_its_spawner(self) -> None:
        with Factory(quiet_lg(), RUNTIMES).runtime() as rt:
            assert isinstance(rt.spawner, Scheduler)
            assert rt.spawner.kind is TaskKind.LOOP

    def test_a_task_given_no_target_runs_in_its_worker(self) -> None:
        with Factory(quiet_lg(), RUNTIMES).runtime() as rt:
            assert rt.spawn(os.getpid).wait(DUE) != os.getpid()
            assert rt.spawn(os.getpid, target=Target.LOCAL).wait(DUE) == os.getpid()

    def test_one_whose_entry_says_local_runs_it_here(self) -> None:
        with Factory(quiet_lg(), RUNTIMES).runtime("io") as rt:
            assert rt.spawn(os.getpid).wait(DUE) == os.getpid()
            assert rt.spawn(os.getpid, target=Target.SCHED).wait(DUE) != os.getpid()

    def test_its_scheduler_is_of_the_kind_its_entry_says(self) -> None:
        with Factory(quiet_lg(), RUNTIMES).runtime("threaded") as rt:
            assert rt.spawner is not None
            assert rt.spawner.kind is TaskKind.THREAD


class TestScheduler:
    def test_another_is_made_on_a_running_runtime(self) -> None:
        factory = Factory(quiet_lg(), RUNTIMES)
        with factory.runtime() as rt:
            other = factory.scheduler(rt, "threaded")
            assert other is not rt.spawner and other.kind is TaskKind.THREAD
            # Named for its entry: its log is not the runtime's own scheduler's
            assert rt.spawner is not None and rt.spawner.name == "sched"
            assert other.name == "sched-threaded"
            assert other.spawn(os.getpid).wait(DUE) != os.getpid()


class TestPool:
    def test_it_holds_tasks_past_its_limit(self) -> None:
        factory = Factory(quiet_lg(), RUNTIMES)
        release = threading.Event()
        with factory.runtime("pooled") as rt:
            pool = factory.pool(rt, "pooled")
            first = pool.spawn(release.wait, DUE, target=Target.LOCAL)
            second = pool.spawn(os.getpid, target=Target.LOCAL)
            try:
                with pytest.raises(TimeoutError):
                    second.wait_accepted(0)  # pending: the first holds the slot
                assert first.alive()
            finally:
                release.set()
            assert second.wait(DUE) == os.getpid()
