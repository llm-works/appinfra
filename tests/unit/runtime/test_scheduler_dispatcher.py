# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's dispatcher: the order its jobs wait in, and the slots a
worker's jobs take. No worker is started."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.runtime.scheduler.dispatcher import Dispatcher, _Queue, _Worker
from appinfra.runtime.scheduler.job import _Job
from appinfra.runtime.scheduler.policy import Lane, Policy
from appinfra.runtime.scheduler.worker import DONE, WAITS


def job(jid: int, *, nested: bool = False) -> _Job:
    made = _Job(jid, len, ("ab",), Lane.SYNC, False, None, None, nested)
    made.handle = MagicMock()
    return made


class TestQueue:
    def test_the_jobs_another_spawned_go_first_each_kind_in_order(self) -> None:
        queue = _Queue()
        for each in (job(1), job(2, nested=True), job(3), job(4, nested=True)):
            queue.add(each)
        assert [queue.take().id for _ in range(len(queue))] == [2, 4, 1, 3]

    @pytest.mark.parametrize("nested", [True, False])
    def test_a_job_dropped_is_not_taken(self, nested: bool) -> None:
        queue, dropped = _Queue(), job(1, nested=nested)
        queue.add(dropped)
        queue.drop(dropped)
        queue.drop(dropped)  # nothing, once it is out
        assert len(queue) == 0

    def test_cleared_it_holds_neither_kind(self) -> None:
        queue = _Queue()
        queue.add(job(1))
        queue.add(job(2, nested=True))
        queue.clear()
        assert len(queue) == 0


def placed(*jids: int) -> tuple[Dispatcher, _Worker]:
    """A dispatcher, and a worker of its with two sync slots that runs *jids*."""
    policy = Policy(max_workers=1, sync_slots=2)
    dispatcher = Dispatcher(
        MagicMock(),
        MagicMock(),
        policy=policy,
        name="sched",
        events=MagicMock(),
        spawner=MagicMock(),
        worker=MagicMock(),
    )
    worker = _Worker(1, MagicMock(), MagicMock(), MagicMock(), policy.slots(), None)
    worker.ready = True
    dispatcher._workers[1] = worker
    for jid in jids:
        each = dispatcher._jobs[jid] = job(jid)
        each.worker = worker.id
        worker.take(each)
    return dispatcher, worker


def free(worker: _Worker) -> int:
    """The sync slots a job can be placed on."""
    return worker.load().free(Lane.SYNC)


class TestAJobThatWaits:
    def test_takes_no_slot_until_it_waits_no_longer(self) -> None:
        dispatcher, worker = placed(7)
        dispatcher._on((WAITS, 7, True))
        assert free(worker) == 2
        dispatcher._on((WAITS, 7, False))
        assert free(worker) == 1

    def test_leaves_its_worker_busy(self) -> None:
        dispatcher, worker = placed(7)
        dispatcher._on((WAITS, 7, True))
        assert worker.load().idle_since is None
        dispatcher._on((DONE, 7, None, None))
        assert worker.load().idle_since is not None

    def test_ending_meanwhile_it_frees_no_second_slot(self) -> None:
        dispatcher, worker = placed(7, 8)
        dispatcher._on((WAITS, 7, True))
        dispatcher._on((DONE, 7, None, None))
        assert (worker.running[Lane.SYNC], worker.waiting) == (1, set())

    def test_said_to_wait_twice_it_gives_one_slot_back(self) -> None:
        dispatcher, worker = placed(7, 8)
        dispatcher._on((WAITS, 7, True))
        dispatcher._on((WAITS, 7, True))
        assert worker.running[Lane.SYNC] == 1

    def test_one_that_has_ended_is_passed_over(self) -> None:
        dispatcher, worker = placed(7, 8)
        dispatcher._on((DONE, 7, None, None))
        dispatcher._on((WAITS, 7, False))
        assert worker.running[Lane.SYNC] == 1

    def test_has_its_slot_again_with_every_slot_taken(self) -> None:
        """One more runs than there are slots, and none is placed."""
        dispatcher, worker = placed(7, 8)
        dispatcher._on((WAITS, 7, True))
        worker.take(job(9))
        dispatcher._on((WAITS, 7, False))
        assert (worker.running[Lane.SYNC], free(worker)) == (3, 0)
