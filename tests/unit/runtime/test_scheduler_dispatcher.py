# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's dispatcher: the order its jobs wait in, and the slots a
worker's jobs take. No worker is started."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.runtime.chan.chan import pickled
from appinfra.runtime.scheduler.board import _LOGGED_IDS, _first_task_ids, _Queue
from appinfra.runtime.scheduler.dispatcher import Dispatcher
from appinfra.runtime.scheduler.fleet import _Worker
from appinfra.runtime.scheduler.job import TOLD_CANCEL, TOLD_KILL, _Job
from appinfra.runtime.scheduler.policy import Lane, Policy
from appinfra.runtime.scheduler.worker import DONE, FORGET, LOST, WAITS


def job(jid: int, *, nested: bool = False) -> _Job:
    made = _Job(
        jid,
        pickled((len, ("ab",))),
        coroutine=False,
        lane=Lane.SYNC,
        isolated=False,
        lg_suffix=None,
        name=None,
        nested=nested,
        scope=None,
    )
    made.handle, made.task_id = MagicMock(), jid  # as the handle sets them
    return made


class TestTaskIds:
    def test_a_log_names_the_count_and_the_first_ids_in_the_jobs_order(self) -> None:
        """Every job counted; at most _LOGGED_IDS ids, in the order given, not
        sorted, and one without a Task yet skipped."""
        jobs = [job(jid) for jid in range(_LOGGED_IDS + 5)]
        for each, task_id in zip(jobs, range(1000, 0, -1)):
            each.task_id = task_id
        jobs[0].task_id = None
        expected = [each.task_id for each in jobs[1 : _LOGGED_IDS + 1]]
        assert _first_task_ids(iter(jobs)) == (len(jobs), expected)

    def test_a_worker_that_ends_logs_its_jobs_count_and_first_ids(self) -> None:
        """Its unfinished jobs, how many and the first ids, in submit order."""
        jids = range(1, _LOGGED_IDS + 6)
        dispatcher, worker = placed(*jids, slots=len(jids))
        for jid in jids:
            dispatcher._board.jobs[jid].task_id = 1000 + jid
        dispatcher._board.worker_ended(worker, RuntimeError("gone"), None)
        (record,) = [
            c
            for c in dispatcher._lg.trace.call_args_list
            if c.args[0] == "worker ended"
        ]
        extra = record.kwargs["extra"]
        assert extra["jobs"] == len(jids)
        assert extra["task_ids"] == [1000 + jid for jid in jids[:_LOGGED_IDS]]

    def test_a_dedicated_worker_that_ends_before_ready_logs_its_job(self) -> None:
        """Its job, not sent yet, is the one its end fails: counted and named."""
        dispatcher, worker = placed()
        isolated = dispatcher._board.jobs[1] = job(1)
        isolated.task_id = 1001
        worker.dedicated_job = isolated
        dispatcher._board.worker_ended(worker, RuntimeError("gone"), None)
        (record,) = [
            c
            for c in dispatcher._lg.trace.call_args_list
            if c.args[0] == "worker ended"
        ]
        extra = record.kwargs["extra"]
        assert (extra["jobs"], extra["task_ids"]) == (1, [1001])


class TestQueue:
    def test_the_first_of_each_kind_may_go_next_the_older_before(self) -> None:
        queue, first = _Queue(), job(1)
        for each in (first, job(2, nested=True), job(3), job(4, nested=True)):
            queue.add(each)
        assert [each.id for each in queue.heads()] == [1, 2]
        queue.drop(first)
        assert [each.id for each in queue.heads()] == [2, 3]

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


def placed(
    *jids: int, slots: int = 2, nested: bool = False
) -> tuple[Dispatcher, _Worker]:
    """A dispatcher, and a worker of its with *slots* sync slots that runs *jids*."""
    policy = Policy(max_workers=1, sync_slots=slots)
    dispatcher = Dispatcher(
        MagicMock(),
        MagicMock(),
        policy=policy,
        name="sched",
        events=MagicMock(),
        spawner=MagicMock(),
        worker=MagicMock(),
    )
    wid = next(dispatcher._fleet._ids)
    worker = _Worker(wid, MagicMock(), MagicMock(), MagicMock(), policy.slots(), None)
    worker.ready = True
    dispatcher._fleet.workers[wid] = worker
    for jid in jids:
        each = dispatcher._board.jobs[jid] = job(jid, nested=nested)
        each.worker = worker.id
        worker.take(each)
    return dispatcher, worker


def queued(dispatcher: Dispatcher) -> _Queue:
    """The sync jobs no worker has."""
    return dispatcher._board.queued[Lane.SYNC]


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

    def test_is_shown_in_the_load_until_it_waits_no_longer(self) -> None:
        dispatcher, worker = placed(7, 8)
        dispatcher._on((WAITS, 7, True))
        assert worker.load().waiting == {Lane.SYNC: 1, Lane.ASYNC: 0}
        dispatcher._on((WAITS, 7, False))
        assert worker.load().waiting == {Lane.SYNC: 0, Lane.ASYNC: 0}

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

    def test_lost_meanwhile_it_frees_no_second_slot_as_it_ends(self) -> None:
        dispatcher, worker = placed(7, 8)
        dispatcher._on((WAITS, 7, True))
        dispatcher._on((LOST, 7))
        dispatcher._on((DONE, 7, None, None))
        assert (worker.running[Lane.SYNC], worker.jobs) == (1, {8})
        assert not worker.waiting and not worker.lost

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

    def test_its_slot_goes_to_no_job_spawned_outside(self) -> None:
        dispatcher, _ = placed(7, slots=1)
        queue, outside, nested = queued(dispatcher), job(8), job(9, nested=True)
        queue.add(outside)
        dispatcher._on((WAITS, 7, True))
        assert outside.worker is None
        queue.add(nested)
        dispatcher._dispatch()
        assert (nested.worker, outside.worker) == (1, None)

    def test_the_slot_of_one_that_has_ended_goes_to_the_oldest_job(self) -> None:
        dispatcher, _ = placed(7, slots=1)
        outside, nested = job(8), job(9, nested=True)
        queued(dispatcher).add(outside)
        queued(dispatcher).add(nested)
        dispatcher._on((DONE, 7, None, None))
        assert (outside.worker, nested.worker) == (1, None)

    def test_one_another_spawned_keeps_out_no_job_spawned_outside(self) -> None:
        dispatcher, _ = placed(7, 8, nested=True)
        outside = job(9)
        queued(dispatcher).add(outside)
        dispatcher._on((WAITS, 7, True))
        assert outside.worker == 1

    def test_a_job_spawned_outside_is_placed_once_those_before_have_ended(
        self,
    ) -> None:
        dispatcher, _ = placed(7, 8, slots=1)
        outside = job(9)
        queued(dispatcher).add(outside)
        dispatcher._on((WAITS, 7, True))
        dispatcher._on((DONE, 8, None, None))
        assert outside.worker is None
        dispatcher._on((DONE, 7, None, None))
        assert outside.worker == 1

    def test_has_its_slot_again_with_every_slot_taken(self) -> None:
        """One more runs than there are slots, and none is placed."""
        dispatcher, worker = placed(7, 8)
        dispatcher._on((WAITS, 7, True))
        worker.take(job(9))
        dispatcher._on((WAITS, 7, False))
        assert (worker.running[Lane.SYNC], free(worker)) == (3, 0)


def forgets(worker: _Worker) -> list[int]:
    """The jobs *worker* was told to forget, in order."""
    sent = [c.args[0] for c in worker.control.send.call_args_list]
    return [jid for kind, jid in sent if kind == FORGET]


class TestAJobToldToStop:
    @pytest.mark.parametrize("level", [TOLD_CANCEL, TOLD_KILL])
    def test_its_worker_forgets_it_once_it_has_ended(self, level: int) -> None:
        """Its worker may have ended it before the stop came, and keeps the
        stop for a job that never comes but for this."""
        dispatcher, worker = placed(7)
        dispatcher._board.stop(7, level, None)
        dispatcher._on((DONE, 7, None, None))
        assert forgets(worker) == [7]

    def test_one_never_told_is_not_forgotten(self) -> None:
        dispatcher, worker = placed(7)
        dispatcher._on((DONE, 7, None, None))
        assert forgets(worker) == []

    def test_on_a_dedicated_worker_it_is_not_forgotten(self) -> None:
        """That worker closes as its job ends, and what it kept goes with it."""
        dispatcher, worker = placed(7)
        worker.dedicated_job = dispatcher._board.jobs[7]
        dispatcher._board.stop(7, TOLD_CANCEL, None)
        dispatcher._on((DONE, 7, None, None))
        assert forgets(worker) == []
