# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler job's handle: what it sends the serving task and how it ends,
on a mocked events channel and a post that runs at once; no runtime."""

from __future__ import annotations

import contextlib
import pickle
from typing import Any
from unittest.mock import MagicMock, call

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    SchedulerFullError,
    StoppedError,
    StopSignal,
)
from appinfra.runtime.chan.chan import pickled
from appinfra.runtime.scheduler.job import (
    STOP,
    SUBMIT,
    TOLD_CANCEL,
    TOLD_KILL,
    Room,
    _Job,
    _JobTask,
)
from appinfra.runtime.scheduler.policy import Lane, Policy
from tests.helpers.rt_io import run_as_rt_io


def job_on(arg: Any) -> _Job:
    """Job 7, a call of len() on *arg*."""
    return _Job(
        7,
        pickled((len, (arg,))),
        coroutine=False,
        lane=Lane.SYNC,
        isolated=False,
        lg_suffix=None,
        name="render",
        scope=None,
    )


def handle(
    *, stop_set: bool = False, room: Room | None = None
) -> tuple[_JobTask, MagicMock, MagicMock, _Job]:
    """A handle with the id 42 of job 7, its events and its end hook; what it
    posts runs at once, as rt-io would run it."""
    events, on_end = MagicMock(), MagicMock()
    job = job_on("ab")
    stop = StopSignal()
    if stop_set:
        stop.set()
    task = _JobTask(MagicMock(), events, job, room, lambda: False, on_end, 42, stop)
    task.bind(MagicMock(), run_as_rt_io)
    return task, events, on_end, job


def sent(events: MagicMock) -> list[Any]:
    return [c.args[0] for c in events.send.call_args_list]


class TestLaunch:
    def test_it_is_its_jobs_handle_under_the_tasks_id_and_name(self) -> None:
        task, _, _, job = handle()
        assert (job.handle, job.task_id, task.name) == (task, 42, "render")

    def test_it_submits_its_job(self) -> None:
        task, events, on_end, job = handle()
        task.launch()
        assert events.send.mock_calls == [call((SUBMIT, job), timeout=0)]
        assert task.is_running() and not on_end.called

    def test_one_stopped_before_is_not_submitted_and_ends_as_stopped(self) -> None:
        task, events, on_end, _ = handle(stop_set=True)
        task.launch()
        assert not events.send.called
        assert (task.stopped, task.exception, task.is_running()) == (True, None, False)
        assert on_end.mock_calls == [call(task)]

    def test_one_the_scheduler_is_gone_for_fails_as_stopped(self) -> None:
        task, events, _, _ = handle()
        events.send.side_effect = ChanClosedError()
        task.launch()
        assert isinstance(task.exception, StoppedError)
        assert not task.stopped and task.join(0)


def places(room: Room) -> int:
    """How many are left in *room*, all of them taken."""
    left = 0
    with contextlib.suppress(SchedulerFullError):
        while True:
            room.take()
            left += 1
    return left


class TestRoom:
    def test_it_has_the_limit_in_each_of_max_workers(self) -> None:
        policy = Policy(max_workers=3, max_threads=2, max_coroutines=5)
        assert [places(Room(policy, lane)) for lane in Lane] == [6, 15]

    def test_full_it_says_which_limit(self) -> None:
        room = Room(Policy(max_workers=1, max_threads=1), Lane.SYNC)
        room.take()
        with pytest.raises(SchedulerFullError, match="max_workers=1, max_threads=1"):
            room.take()

    def test_without_a_limit_it_is_never_full(self) -> None:
        room = Room(Policy(max_workers=1), Lane.SYNC)
        for _ in range(1000):
            room.take()

    def test_the_error_crosses_to_another_process(self) -> None:
        error = pickle.loads(pickle.dumps(SchedulerFullError("full")))
        assert isinstance(error, SchedulerFullError) and str(error) == "full"


class TestPlaceInTheRoom:
    def room(self) -> Room:
        return Room(Policy(max_workers=1, max_threads=1), Lane.SYNC)

    def test_a_launch_takes_one_and_the_calls_end_gives_it_back(self) -> None:
        room = self.room()
        task, _, _, _ = handle(room=room)
        task.launch()
        with pytest.raises(SchedulerFullError):
            handle(room=room)[0].launch()
        task.settle(1, None)
        task.settle(2, None)  # once: a later outcome is dropped
        assert places(room) == 1

    def test_it_is_free_as_the_end_is_told(self) -> None:
        """What a Pool launches from there finds it."""
        room = self.room()
        task, _, on_end, _ = handle(room=room)
        on_end.side_effect = lambda _: room.take()
        task.launch()
        task.settle(1, None)
        assert on_end.called

    def test_one_never_submitted_leaves_it_as_it_was(self) -> None:
        room = self.room()
        handle(room=room, stop_set=True)[0].launch()
        gone, events, _, _ = handle(room=room)
        events.send.side_effect = ChanClosedError()
        gone.launch()
        assert places(room) == 1

    def test_a_kill_that_ended_the_task_as_it_launched_frees_it(self) -> None:
        room = self.room()
        task, _, _, _ = handle(room=room)
        task.settle(None, StoppedError("the task was stopped"))
        task.launch()
        assert places(room) == 1


class TestStop:
    def test_a_cancel_sets_the_stop_and_is_sent_once(self) -> None:
        task, events, _, _ = handle()
        task.cancel()
        task.cancel()
        assert task.stop.is_set()
        # No cancel reached the handle through a runtime: no policy to send
        assert sent(events) == [(STOP, 7, TOLD_CANCEL, None)]

    def test_a_kill_is_sent_after_a_cancel_and_not_a_cancel_after_it(self) -> None:
        task, events, _, _ = handle()
        task.cancel()
        task.hard_stop()
        task.cancel()
        assert sent(events) == [
            (STOP, 7, TOLD_CANCEL, None),
            (STOP, 7, TOLD_KILL, None),
        ]

    def test_a_kill_during_anothers_returns_with_a_stop_sent(self) -> None:
        """It gives the job's place back next: what is spawned there must come
        after the stop."""
        task, events, _, _ = handle()
        queued: list[Any] = []
        seen_by_second: list[Any] = []

        def send(event: Any, timeout: float | None) -> None:
            if events.send.call_count == 1:  # the first is about to queue its own
                task.hard_stop()
                seen_by_second.extend(queued)
            queued.append(event)

        events.send.side_effect = send
        task.hard_stop()
        assert seen_by_second == [(STOP, 7, TOLD_KILL, None)]

    def test_a_stop_for_a_scheduler_that_is_gone_is_dropped(self) -> None:
        task, events, _, _ = handle()
        events.send.side_effect = ChanClosedError()
        task.hard_stop()
        assert task.stop.is_set()


class TestSettle:
    def test_it_ends_with_the_result(self) -> None:
        task, _, on_end, _ = handle()
        task.settle(2, None)
        assert (task.result, task.exception, task.stopped) == (2, None, False)
        assert on_end.mock_calls == [call(task)] and not task.is_running()

    def test_it_ends_with_the_error(self) -> None:
        task, _, _, _ = handle()
        error = ValueError("boom")
        task.settle(None, error)
        assert task.exception is error and not task.stopped

    def test_a_stop_iteration_is_a_runtime_error_as_for_any_task(self) -> None:
        task, _, _, _ = handle()
        error = StopIteration()
        task.settle(None, error)
        assert isinstance(task.exception, RuntimeError)
        assert str(task.exception) == "task 42 raised StopIteration"
        assert task.exception.__cause__ is error

    def test_a_stop_error_of_one_cancelled_ends_it_as_stopped(self) -> None:
        task, _, _, _ = handle()
        task.cancel()
        task.settle(None, StoppedError("the task was stopped"))
        assert task.stopped and task.exception is None

    def test_a_stop_error_of_one_not_cancelled_is_its_error(self) -> None:
        task, _, _, _ = handle()
        error = StoppedError("the scheduler is stopped")
        task.settle(None, error)
        assert task.exception is error and not task.stopped

    def test_a_result_of_one_cancelled_is_kept(self) -> None:
        task, _, _, _ = handle()
        task.cancel()
        task.settle(2, None)
        assert (task.result, task.stopped) == (2, False)

    def test_a_later_outcome_is_dropped(self) -> None:
        task, _, on_end, _ = handle()
        task.settle(2, None)
        task.settle(None, ValueError("late"))
        assert (task.result, task.exception) == (2, None)
        assert on_end.mock_calls == [call(task)]

    def test_it_lets_go_of_the_jobs_call(self) -> None:
        """Its bytes, and the channels in its arguments."""
        job = job_on(Chan(None))
        shared = MagicMock(), MagicMock(), job, None, lambda: False
        task = _JobTask(*shared, MagicMock(), 42, StopSignal())
        task.settle(1, None)
        assert job.call == (b"", ()) and task.result == 1

    def test_one_refused_a_place_lets_go_of_it_too(self) -> None:
        """Ended without settle(), as the runtime ends what it cannot launch."""
        room = Room(Policy(max_workers=1, max_threads=1), Lane.SYNC)
        room.take()
        task, _, _, job = handle(room=room)
        with pytest.raises(SchedulerFullError) as refused:
            task.launch()
        task._raised(refused.value)
        task._end()
        assert job.call == (b"", ()) and task.exception is refused.value

    def test_it_has_ended_even_if_reporting_its_end_raises(self) -> None:
        task, _, on_end, _ = handle()
        on_end.side_effect = RuntimeError("hook")
        with pytest.raises(RuntimeError, match="hook"):
            task.settle(2, None)
        assert task.join(0)
