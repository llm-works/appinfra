# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler's dispatcher: which worker has which job, and what a job held
for a worker still starting ends with. No worker is started."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.runtime import SchedulerFullError, StoppedError
from appinfra.runtime.chan.chan import pickled
from appinfra.runtime.scheduler.board import _LOGGED_IDS, _first_task_ids
from appinfra.runtime.scheduler.dispatcher import Dispatcher
from appinfra.runtime.scheduler.fleet import _Worker
from appinfra.runtime.scheduler.job import SUBMIT, TOLD_CANCEL, TOLD_KILL, _Job
from appinfra.runtime.scheduler.policy import Lane, Load, Policy, WorkerLoad
from appinfra.runtime.scheduler.worker import CANCEL, DONE, FORGET, JOB, LOST, READY


def job(jid: int) -> _Job:
    made = _Job(
        jid,
        pickled((len, ("ab",))),
        coroutine=False,
        lane=Lane.SYNC,
        isolated=False,
        lg_suffix=None,
        name=None,
        scope=None,
    )
    made.handle, made.task_id = MagicMock(), jid  # as the handle sets them
    made.handle.stop.is_set.return_value = False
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
        dispatcher, worker = placed(*jids)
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


def placed(
    *jids: int, ready: bool = True, policy: Policy = Policy(max_workers=1)
) -> tuple[Dispatcher, _Worker]:
    """A dispatcher, and a worker of its, *ready* or starting, given *jids*."""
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
    worker = _Worker(wid, MagicMock(), MagicMock(), MagicMock(), None)
    worker.ready = ready
    dispatcher._fleet.workers[wid] = worker
    dispatcher._stop = MagicMock()
    dispatcher._stop.is_set.return_value = False
    for jid in jids:
        dispatcher._on((SUBMIT, job(jid)))
    return dispatcher, worker


def given(worker: _Worker, kind: str = JOB) -> list[int]:
    """The ids of the jobs *worker* was sent, or told *kind* of, in order."""
    sent = [c.args[0] for c in worker.control.send.call_args_list]
    return [about.id if kind == JOB else about[0] for k, about in sent if k == kind]


class TestAJobGivenToAWorker:
    def test_is_sent_at_once_to_one_that_is_ready(self) -> None:
        _, worker = placed(7, 8)
        assert given(worker) == [7, 8]
        assert (worker.running[Lane.SYNC], worker.load().idle_since) == (2, None)

    def test_counts_and_is_sent_as_its_worker_gets_ready(self) -> None:
        dispatcher, worker = placed(8, 7, ready=False)
        assert given(worker) == [] and worker.running[Lane.SYNC] == 2
        dispatcher._on((READY, worker.id))
        assert given(worker) == [7, 8]  # in the order they were spawned
        assert worker.load().idle_since is None

    def test_stopped_before_its_worker_is_ready_is_never_sent(self) -> None:
        dispatcher, worker = placed(7, 8, ready=False)
        stopped = dispatcher._board.jobs[7]
        dispatcher._board.stop(7, TOLD_CANCEL, None)
        dispatcher._on((READY, worker.id))
        assert given(worker) == [8] and given(worker, CANCEL) == []
        (settled,) = stopped.handle.settle.call_args_list
        assert isinstance(settled.args[1], StoppedError)

    def test_fails_with_its_worker_if_that_ends_before_it_is_ready(self) -> None:
        dispatcher, worker = placed(7, ready=False)
        held, error = dispatcher._board.jobs[7], RuntimeError("gone")
        dispatcher._board.worker_ended(worker, error, None)
        held.handle.settle.assert_called_once_with(None, error)
        assert not dispatcher._board.jobs

    def test_lost_it_counts_until_it_ends(self) -> None:
        dispatcher, worker = placed(7, 8)
        dispatcher._on((LOST, 7))
        assert (worker.running[Lane.SYNC], worker.retiring) == (2, True)
        dispatcher._on((DONE, 7, None, None))
        assert (worker.running[Lane.SYNC], worker.jobs, worker.lost) == (1, {8}, set())

    def test_a_starting_worker_that_has_one_is_not_retired(self) -> None:
        """Its job would be sent after its close."""

        class RetiresAll(Policy):
            def retire(self, load: Load) -> list[int]:
                return [w.id for w in load.workers]

        dispatcher, worker = placed(7, ready=False, policy=RetiresAll(max_workers=1))
        dispatcher._fleet.retire(dispatcher._board.load())
        assert not worker.retiring
        dispatcher._on((READY, worker.id))
        dispatcher._fleet.retire(dispatcher._board.load())
        assert worker.retiring

    def test_one_the_policy_finds_no_room_for_ends_alone(self) -> None:
        """As with a has_room() of its own, stricter than the limits spawn()
        counts: the scheduler and the jobs it has go on."""

        class TwoInAll(Policy):
            def has_room(self, w: WorkerLoad, lane: Lane) -> bool:
                return w.busy < 2

        dispatcher, worker = placed(7, 8, policy=TwoInAll(max_workers=1))
        refused = job(9)
        dispatcher._on((SUBMIT, refused))
        (settled,) = refused.handle.settle.call_args_list
        assert isinstance(settled.args[1], SchedulerFullError)
        assert set(dispatcher._board.jobs) == worker.jobs == {7, 8}

    @pytest.mark.parametrize("wid", [1, 9])
    def test_a_policy_that_names_a_worker_without_room_raises(self, wid: int) -> None:
        """A full worker, and one there is not."""

        class Places(Policy):
            def place(self, lane: Lane, load: Load) -> int | None:
                return wid if load.workers[0].busy else 1

        dispatcher, _ = placed(7, policy=Places(max_workers=1, max_threads=1))
        with pytest.raises(ValueError, match="it has no room"):
            dispatcher._on((SUBMIT, job(8)))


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
