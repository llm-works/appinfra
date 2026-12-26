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
    ready: bool = True,
    idle_since: float | None = None,
    dedicated: bool = False,
) -> WorkerLoad:
    return WorkerLoad(
        id=wid,
        ready=ready,
        running={Lane.SYNC: sync, Lane.ASYNC: aio},
        idle_since=idle_since,
        dedicated=dedicated,
    )


def own(wid: int, **kwargs: object) -> WorkerLoad:
    """A dedicated worker: started for one target=Target.ISOLATED job, idle here."""
    return worker(wid, dedicated=True, **kwargs)  # type: ignore[arg-type]


def load(*workers: WorkerLoad, now: float = 100.0) -> Load:
    return Load(now=now, workers=workers)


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
    @pytest.mark.parametrize("lane", list(Lane))
    def test_a_new_worker_while_the_others_are_busy(self, lane: Lane) -> None:
        """An async job too: a coroutine that computes holds its worker's loop."""
        policy = Policy(max_workers=3)
        assert policy.place(lane, load()) is None
        assert policy.place(lane, load(worker(1, aio=1), worker(2, sync=1))) is None

    def test_an_idle_worker_before_a_new_one(self) -> None:
        jobs = load(worker(1, aio=5), worker(2))
        assert Policy(max_workers=8).place(Lane.SYNC, jobs) == 2

    def test_at_max_workers_the_least_busy_one(self) -> None:
        jobs = load(worker(1, aio=5), worker(2, sync=2))
        assert Policy(max_workers=2).place(Lane.SYNC, jobs) == 2

    def test_of_workers_as_busy_a_ready_one_then_the_oldest(self) -> None:
        policy = Policy(max_workers=3)
        workers = worker(1, ready=False), worker(3), worker(2)
        assert policy.place(Lane.SYNC, load(*workers)) == 2

    def test_one_starting_with_no_job_yet(self) -> None:
        jobs = load(worker(1, aio=1), worker(2, ready=False))
        assert Policy(max_workers=8).place(Lane.ASYNC, jobs) == 2

    def test_at_max_workers_the_least_busy_one_with_room(self) -> None:
        policy = Policy(max_workers=2, max_threads=2)
        workers = load(worker(1, sync=2), worker(2, sync=1, aio=9))
        assert policy.place(Lane.SYNC, workers) == 2

    def test_a_worker_full_in_one_lane_takes_the_other(self) -> None:
        policy = Policy(max_workers=1, max_threads=1, max_coroutines=1)
        assert policy.place(Lane.ASYNC, load(worker(1, sync=1))) == 1
        assert policy.place(Lane.SYNC, load(worker(1, sync=1))) is None


class TestHasRoom:
    def test_below_its_lanes_limit(self) -> None:
        policy = Policy(max_threads=2, max_coroutines=3)
        w = worker(1, sync=2, aio=2)
        assert [policy.has_room(w, lane) for lane in Lane] == [False, True]

    def test_always_without_a_limit(self) -> None:
        w = worker(1, sync=10_000, aio=10_000)
        assert all(Policy().has_room(w, lane) for lane in Lane)


class TestStart:
    def test_up_to_min_workers(self) -> None:
        assert Policy(min_workers=2).start(load()) == 2
        assert Policy(min_workers=2).start(load(worker(1, ready=False))) == 1

    def test_none_beyond_min_workers(self) -> None:
        assert Policy().start(load()) == 0
        assert Policy(max_workers=8).start(load(worker(1, sync=3))) == 0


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

    def test_given_no_other_job(self) -> None:
        policy = Policy(max_workers=1)
        assert policy.place(Lane.SYNC, load(worker(1, sync=1), own(2))) == 1

    def test_not_counted_toward_min_workers(self) -> None:
        assert Policy(min_workers=1).start(load(own(1), own(2))) == 1

    def test_not_counted_toward_max_workers(self) -> None:
        jobs = load(worker(1, sync=1), own(2), own(3))
        assert Policy(max_workers=2).place(Lane.SYNC, jobs) is None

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
            {"max_threads": 0},
            {"max_coroutines": 0},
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
            {"max_threads": True},
            {"max_coroutines": 1.5},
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
