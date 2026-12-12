# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The Scheduler's default Policy: which lane a job takes, which worker it goes
to, when workers start and retire. Pure decisions over a Load snapshot."""

from __future__ import annotations

import math
import os

import pytest

from appinfra.runtime.scheduler import Lane, Load, Policy, WorkerLoad


def worker(
    wid: int,
    *,
    sync: int = 0,
    aio: int = 0,
    waiting: int = 0,
    ready: bool = True,
    idle_since: float | None = None,
    slots: tuple[int, int] = (1, 100),
    dedicated: bool = False,
) -> WorkerLoad:
    return WorkerLoad(
        id=wid,
        ready=ready,
        slots={Lane.SYNC: slots[0], Lane.ASYNC: slots[1]},
        running={Lane.SYNC: sync, Lane.ASYNC: aio},
        waiting={Lane.SYNC: waiting, Lane.ASYNC: 0},
        idle_since=idle_since,
        dedicated=dedicated,
    )


def own(wid: int, **kwargs: object) -> WorkerLoad:
    """A dedicated worker: started for one target=Target.ISOLATED job, idle here."""
    return worker(wid, slots=(1, 0), dedicated=True, **kwargs)  # type: ignore[arg-type]


def load(
    *workers: WorkerLoad,
    sync: int = 0,
    aio: int = 0,
    now: float = 100.0,
    late: int = 0,
) -> Load:
    queued = {Lane.SYNC: sync, Lane.ASYNC: aio}
    return Load(now=now, queued=queued, workers=workers, late=late)


def plain(n: int) -> int:
    return n


async def coro(n: int) -> int:
    return n


class AsyncCallable:
    async def __call__(self) -> None: ...


class TestDefaults:
    def test_a_worker_has_a_minute_to_get_ready(self) -> None:
        """Enough for a worker whose imports are heavy: the deadline is for
        one that hangs."""
        assert Policy().ready_timeout == 60.0

    def test_max_workers_counts_the_cores_the_process_may_run_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Limited to 2 of a 64-core machine's CPUs, as a cpuset or taskset
        does: every one of those 2 but one."""
        monkeypatch.setattr(os, "cpu_count", lambda: 64)
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1}, raising=False)
        assert Policy().max_workers == 1

    def test_max_workers_without_an_affinity_counts_every_core(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A platform without CPU affinity, as macOS."""
        monkeypatch.setattr(os, "cpu_count", lambda: 8)
        monkeypatch.delattr(os, "sched_getaffinity", raising=False)
        assert Policy().max_workers == 7


class TestLane:
    def test_a_coroutine_function_takes_the_async_lane(self) -> None:
        assert Policy().lane(coro) is Lane.ASYNC
        assert Policy().lane(AsyncCallable()) is Lane.ASYNC

    def test_a_plain_function_takes_the_sync_lane(self) -> None:
        assert Policy().lane(plain) is Lane.SYNC


class TestPlace:
    def test_the_least_busy_ready_worker_with_a_free_slot(self) -> None:
        busy = worker(1, aio=5)
        idle = worker(2)
        assert Policy().place(Lane.SYNC, load(busy, idle)) == 2

    def test_ties_go_to_the_oldest_worker(self) -> None:
        assert Policy().place(Lane.SYNC, load(worker(3), worker(2))) == 2

    def test_of_workers_as_busy_the_one_with_fewer_jobs_that_wait(self) -> None:
        assert Policy().place(Lane.SYNC, load(worker(1, waiting=3), worker(2))) == 2

    def test_none_while_no_ready_worker_has_a_free_slot(self) -> None:
        full = worker(1, sync=1)
        starting = worker(2, ready=False)
        assert Policy().place(Lane.SYNC, load(full, starting)) is None

    def test_a_worker_full_in_one_lane_takes_the_other(self) -> None:
        assert Policy().place(Lane.ASYNC, load(worker(1, sync=1))) == 1

    def test_not_beside_a_running_one_while_a_worker_starts_for_it(self) -> None:
        starting = worker(2, ready=False)
        assert (
            Policy().place(Lane.ASYNC, load(worker(1, aio=1), starting, aio=1)) is None
        )

    def test_beside_a_running_one_while_starts_hang(self) -> None:
        """A worker was killed as late: the one starting now may hang too, and
        no job waits for it."""
        starting = worker(2, ready=False)
        jobs = load(worker(1, aio=1), starting, aio=1, late=1)
        assert Policy().place(Lane.ASYNC, jobs) == 1

    def test_an_idle_worker_while_another_starts(self) -> None:
        starting = worker(2, ready=False)
        assert Policy().place(Lane.ASYNC, load(worker(1), starting, aio=1)) == 1

    def test_beside_a_running_one_once_none_starts(self) -> None:
        assert Policy().place(Lane.ASYNC, load(worker(1, aio=1), aio=1)) == 1

    def test_not_held_for_a_worker_a_sync_job_takes_first(self) -> None:
        """The sync lane is placed first: the worker starting is for the sync
        job queued, so an async job gains nothing by waiting for it."""
        starting = worker(2, ready=False)
        jobs = load(worker(1, sync=1), starting, sync=1, aio=1)
        assert Policy().place(Lane.ASYNC, jobs) == 1

    def test_held_for_a_worker_left_once_the_sync_jobs_have_theirs(self) -> None:
        starting = (worker(2, ready=False), worker(3, ready=False))
        jobs = load(worker(1, sync=1), *starting, sync=1, aio=1)
        assert Policy().place(Lane.ASYNC, jobs) is None


class TestStart:
    def test_up_to_min_workers_first(self) -> None:
        assert Policy(min_workers=2).start(load()) == 2

    def test_by_default_none_before_a_job_comes(self) -> None:
        assert Policy().start(load()) == 0

    def test_nothing_while_no_job_waits(self) -> None:
        assert Policy(max_workers=8).start(load(worker(1))) == 0

    def test_one_per_sync_job_waiting(self) -> None:
        full = worker(1, sync=1)
        assert Policy(max_workers=8).start(load(full, sync=3)) == 3

    def test_workers_starting_count_toward_the_waiting(self) -> None:
        full = worker(1, sync=1)
        starting = worker(2, ready=False)
        assert Policy(max_workers=8).start(load(full, starting, sync=3)) == 2

    def test_one_per_async_job_waiting(self) -> None:
        """Not packed into a worker's async slots: a coroutine that computes
        holds its worker's loop."""
        running = worker(1, aio=1)
        assert Policy(max_workers=8).start(load(running, aio=3)) == 3

    def test_idle_workers_take_the_jobs_waiting_first(self) -> None:
        assert Policy(max_workers=8).start(load(worker(1), worker(2), aio=3)) == 1

    def test_a_worker_whose_job_waits_is_not_idle(self) -> None:
        """The slot its job gave back is for what that job waits for."""
        assert Policy(max_workers=8).start(load(worker(1, waiting=1), sync=1)) == 1

    def test_never_past_max_workers(self) -> None:
        full = worker(1, sync=1)
        assert Policy(max_workers=4).start(load(full, sync=10)) == 3


class TestRetire:
    def test_a_worker_idle_past_the_timeout(self) -> None:
        idle = worker(2, idle_since=50.0)
        policy = Policy(idle_timeout=30.0)
        assert policy.retire(load(worker(1, sync=1), idle, now=100.0)) == [2]

    def test_not_before_the_timeout(self) -> None:
        idle = worker(2, idle_since=90.0)
        policy = Policy(idle_timeout=30.0)
        assert policy.retire(load(worker(1, sync=1), idle, now=100.0)) == []

    def test_never_below_min_workers_and_the_oldest_stays(self) -> None:
        idle = [worker(i, idle_since=0.0) for i in (1, 2, 3)]
        policy = Policy(min_workers=1, idle_timeout=30.0)
        assert sorted(policy.retire(load(*idle, now=100.0))) == [2, 3]

    def test_next_check_is_the_soonest_idle_expiry(self) -> None:
        policy = Policy(idle_timeout=30.0)
        workers = (worker(1), worker(2, idle_since=80.0), worker(3, idle_since=75.0))
        assert policy.next_check(load(*workers, now=100.0)) == pytest.approx(5.0)

    def test_no_next_check_without_a_worker_to_retire(self) -> None:
        policy = Policy(min_workers=1, idle_timeout=30.0)
        assert policy.next_check(load(worker(1, idle_since=0.0))) is None


class TestDedicatedWorkers:
    """A target=Target.ISOLATED job's worker is the scheduler's to start and retire:
    the default decisions leave it out of every count."""

    def test_no_free_slot_for_any_other_job(self) -> None:
        assert [own(1).free(lane) for lane in Lane] == [0, 0]
        assert Policy().place(Lane.SYNC, load(own(1))) is None

    def test_not_counted_toward_min_workers(self) -> None:
        assert Policy(min_workers=1).start(load(own(1), own(2))) == 1

    def test_not_counted_toward_max_workers(self) -> None:
        full = worker(1, sync=1)
        policy = Policy(max_workers=2)
        assert policy.start(load(full, own(2), own(3), sync=5)) == 1

    def test_one_starting_takes_no_job_waiting(self) -> None:
        full = worker(1, sync=1)
        starting = own(2, ready=False)
        assert Policy(max_workers=8).start(load(full, starting, sync=1)) == 1

    def test_never_retired_by_the_policy(self) -> None:
        idle = own(2, idle_since=0.0)
        policy = Policy(min_workers=1, idle_timeout=30.0)
        assert policy.retire(load(worker(1), idle, now=100.0)) == []
        assert policy.next_check(load(worker(1), idle, now=100.0)) is None


class TestRefused:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_workers": 0},
            {"min_workers": -1},
            {"min_workers": 3, "max_workers": 2},
            {"sync_slots": 0},
            {"async_slots": 0},
            {"idle_timeout": -1.0},
            {"ready_timeout": 0.0},
            {"idle_timeout": float("nan")},
            {"ready_timeout": float("nan")},
        ],
    )
    def test_invalid_settings(self, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValueError):
            Policy(**kwargs)  # type: ignore[arg-type]

    def test_timeouts_may_be_infinite(self) -> None:
        """Never: not refused with NaN."""
        policy = Policy(idle_timeout=float("inf"), ready_timeout=float("inf"))
        assert (policy.idle_timeout, policy.ready_timeout) == (math.inf, math.inf)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_workers": 2.0},  # as YAML gives "2.0"
            {"min_workers": "1"},
            {"sync_slots": True},
            {"async_slots": 1.5},
            {"idle_timeout": "30"},
            {"idle_timeout": True},
            {"ready_timeout": "60"},
        ],
        ids=[
            "float count",
            "str count",
            "bool count",
            "fraction",
            "str",
            "bool",
            "ready",
        ],
    )
    def test_a_setting_of_the_wrong_type(self, kwargs: dict[str, object]) -> None:
        """Refused as it is made, not at the Scheduler's first dispatch."""
        name = next(iter(kwargs))
        with pytest.raises(TypeError, match=name):
            Policy(**kwargs)  # type: ignore[arg-type]

    def test_idle_timeout_takes_whole_seconds(self) -> None:
        assert Policy(idle_timeout=5).idle_timeout == 5
