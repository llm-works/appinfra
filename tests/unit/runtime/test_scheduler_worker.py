# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler worker's wait for its runners, its control loop, its sync jobs
and what its shutdown hook is told, on channels that only answer recv() or
iteration and a patched task: no process or thread is started, and a loop
only to run a job's follower."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import MagicMock, call, patch

import pytest

from appinfra.runtime import (
    SchedulerHooks,
    StoppedError,
    StopToken,
    TaskDone,
    WorkerInfo,
)
from appinfra.runtime.scheduler import worker
from appinfra.runtime.scheduler.worker import (
    CANCEL,
    CLOSE,
    JOB,
    KILL,
    _control,
    _Running,
    _SyncJobs,
    _wait_for,
)


def end(error: BaseException | None = None) -> TaskDone:
    """A runner's end as it comes on the channel, with *error* or none."""
    return TaskDone(task_id=1, name=None, result=None, error=error)


def running() -> StopToken:
    """The token of a worker nothing has stopped."""
    return StopToken()


def stopped() -> StopToken:
    """The token of a worker told to stop."""
    token = StopToken()
    token.stop()
    return token


def ended(*ends: TaskDone) -> MagicMock:
    """The runners' channel as _wait_for() uses it: each recv() returns the
    next of *ends*."""
    chan = MagicMock()
    chan.recv.side_effect = list(ends)
    return chan


# The control task's id, apart from the runners' (end())
CONTROL_ID = 99


def control_end(error: BaseException | None) -> TaskDone:
    """The control task's end as it comes on the channel."""
    return TaskDone(task_id=CONTROL_ID, name=None, result=None, error=error)


def wait_for(chan: MagicMock, runners: int, token: StopToken) -> StoppedError | None:
    """_wait_for() with the control task's id, its sync jobs a mock."""
    return _wait_for(chan, runners, token, CONTROL_ID, MagicMock(spec=_SyncJobs))


class TestWaitFor:
    def test_the_control_tasks_end_closes_the_sync_jobs_uncounted(self) -> None:
        """Its end comes even if the worker's stop came before its call: it
        closes the sync jobs with that stop, and the wait goes on for the
        sync jobs' own end, counted as a runner's."""
        stop = StoppedError("the control task was stopped")
        chan = ended(control_end(stop), end(StoppedError("the sync jobs stopped")))
        sync = MagicMock(spec=_SyncJobs)
        returned = _wait_for(chan, 1, stopped(), CONTROL_ID, sync)
        assert str(returned) == "the sync jobs stopped"
        assert sync.close.mock_calls == [call(stop)]
        assert chan.recv.call_count == 2

    def test_a_control_task_failing_ends_the_wait_with_its_error(self) -> None:
        """Not the worker's stop: a failure, as a runner's. The jobs it would
        have started or stopped are its worker's, which fails with them."""
        chan = ended(control_end(ValueError("control failed")), end())
        with pytest.raises(ValueError, match="control failed"):
            wait_for(chan, 1, running())
        assert chan.recv.call_count == 1

    def test_a_control_task_that_returned_closes_them_with_why(self) -> None:
        """It returns only once its Chan is closed: no job comes any more."""
        chan = ended(control_end(None), end())
        sync = MagicMock(spec=_SyncJobs)
        assert _wait_for(chan, 1, running(), CONTROL_ID, sync) is None
        (error,) = sync.close.call_args.args
        assert isinstance(error, RuntimeError)

    def test_a_runner_failing_ends_the_wait_with_its_error(self) -> None:
        """A failed runner reported nothing for the job it lost: the wait
        ends at once, the other runners not waited for, which idle never
        end."""
        chan = ended(end(ValueError("runner failed")))
        with pytest.raises(ValueError, match="runner failed"):
            wait_for(chan, 3, running())
        assert chan.recv.call_count == 1

    def test_a_runner_ending_as_stopped_does_not_end_the_wait(self) -> None:
        """An end the worker's stop gave a runner is no failure: the runners
        after it are waited for, one may run a job whose outcome is sent
        before the worker leaves. The first of them is what is returned."""
        chan = ended(
            end(StoppedError("the first runner was stopped")),
            end(),
            end(StoppedError("the last runner was stopped")),
        )
        stop = wait_for(chan, 3, stopped())
        assert str(stop) == "the first runner was stopped"
        assert chan.recv.call_count == 3

    def test_a_stopped_error_of_a_runners_own_ends_the_wait(self) -> None:
        """A runner ending with StoppedError while the worker runs was not
        stopped by it: a failure as any, the other runners not waited for."""
        chan = ended(end(StoppedError("raised in the runner's receive")))
        with pytest.raises(StoppedError, match="raised in the runner's receive"):
            wait_for(chan, 3, running())
        assert chan.recv.call_count == 1

    def test_a_runner_failing_after_one_was_stopped_gives_its_error(self) -> None:
        chan = ended(
            end(StoppedError("the runner was stopped")),
            end(ValueError("runner failed")),
        )
        with pytest.raises(ValueError, match="runner failed"):
            wait_for(chan, 3, stopped())

    def test_runners_that_all_return_raise_nothing(self) -> None:
        chan = ended(end(), end())
        assert wait_for(chan, 2, running()) is None
        assert chan.recv.call_count == 2


def stopped_after(*messages: tuple[str, Any]) -> Iterator[Any]:
    """A control channel's iteration: *messages*, then the worker's stop
    ends the wait for the next."""
    yield from messages
    raise StoppedError("task stopped")


def controlled(*messages: tuple[str, Any], begun: bool = True) -> tuple[Any, Any]:
    """Run the control loop over *messages* until the worker's stop; returns
    what it called on the running jobs and on the sync ones. *begun* is
    whether the calls of the jobs it is told to stop have begun."""
    control = MagicMock()
    running, sync = MagicMock(spec=_Running), MagicMock(spec=_SyncJobs)
    sync.drop.return_value = not begun
    control.__iter__.return_value = stopped_after(*messages)
    with pytest.raises(StoppedError, match="task stopped"):
        _control(control, running, sync)
    return running, sync


class TestControl:
    def test_it_cancels_the_jobs_asked_for_until_the_workers_stop(self) -> None:
        """The control loop cancels each job it is told to, and the worker's
        stop ends it: the jobs running then stop with the worker's token,
        not through the control loop."""
        running, _ = controlled((CANCEL, 7))
        assert running.mock_calls == [call.cancel(7)]

    def test_it_hard_stops_a_job_asked_for(self) -> None:
        running, _ = controlled((KILL, 7))
        assert running.mock_calls == [call.kill(7)]

    def test_a_sync_job_not_begun_is_dropped_not_stopped(self) -> None:
        """A cancel or a kill of a sync job whose call has not begun ends
        the job there: its task, which then never calls it, is left alone."""
        running, sync = controlled((CANCEL, 7), (KILL, 8), begun=False)
        assert sync.drop.mock_calls == [call(7), call(8)]
        assert running.mock_calls == []

    def test_a_message_of_an_unknown_kind_fails_it(self) -> None:
        """Never taken for a cancel: no job is stopped for it."""
        control = MagicMock()
        running, sync = MagicMock(spec=_Running), MagicMock(spec=_SyncJobs)
        sync.drop.return_value = False
        control.__iter__.return_value = stopped_after(("ping", 7))
        with pytest.raises(ValueError, match="ping"):
            _control(control, running, sync)
        assert running.mock_calls == []
        assert sync.drop.mock_calls == []

    def test_it_starts_the_sync_jobs_sent_and_closes_when_told(self) -> None:
        job = (7, len, ("ab",), None)
        _, sync = controlled((JOB, job), (CLOSE, None))
        assert sync.mock_calls == [call.start(job), call.close(None)]


def sync_jobs() -> tuple[_SyncJobs, MagicMock, MagicMock, MagicMock]:
    """A worker's sync jobs over mocks: the running jobs, which start no
    task, the events channel and the one the end is sent on."""
    running, events, ends = MagicMock(spec=_Running), MagicMock(), MagicMock()
    return _SyncJobs(running, events, ends), running, events, ends


def call_of(running: MagicMock) -> None:
    """Make the call the last started job's task would, on its thread."""
    _, fn, args, _ = running.spawn.call_args.args
    fn(*args)


def reported(events: MagicMock) -> list[tuple[Any, ...]]:
    """The outcomes sent so far: (job id, result, the error's type)."""
    sent = [c.args[0] for c in events.send.call_args_list]
    return [(jid, result, type(error)) for _, jid, result, error in sent]


class TestSyncJobs:
    def test_a_jobs_call_reports_its_result(self) -> None:
        sync, running, events, _ = sync_jobs()
        sync.start((7, len, ("ab",), None))
        call_of(running)
        assert reported(events) == [(7, 2, type(None))]
        assert running.finish.mock_calls == [call(7)]

    def test_a_jobs_call_reports_what_it_raised(self) -> None:
        sync, running, events, _ = sync_jobs()
        sync.start((7, len, (5,), None))
        call_of(running)
        assert reported(events) == [(7, None, TypeError)]

    def test_a_job_the_runtime_refuses_fails_with_why(self) -> None:
        sync, running, events, _ = sync_jobs()
        running.spawn.side_effect = RuntimeError("no more tasks")
        sync.start((7, len, ("ab",), None))
        assert reported(events) == [(7, None, RuntimeError)]

    def test_a_job_dropped_before_its_call_never_runs(self) -> None:
        """Dropped first, the job ends as cancelled, once: its task's call,
        coming after, calls nothing and reports nothing."""
        sync, running, events, _ = sync_jobs()
        fn = MagicMock()
        sync.start((7, fn, (), None))
        assert sync.drop(7)
        call_of(running)
        assert not fn.called
        assert reported(events) == [(7, None, StoppedError)]

    def test_a_job_whose_call_began_is_not_dropped(self) -> None:
        sync, running, events, _ = sync_jobs()
        sync.start((7, len, ("ab",), None))
        call_of(running)
        assert not sync.drop(7)
        assert not sync.drop(8)  # nor one it never had
        assert reported(events) == [(7, 2, type(None))]

    def test_closed_the_end_waits_for_the_last_job(self) -> None:
        """The end is sent once, as the last job reports: neither at the
        close with one left, nor again at a second close."""
        sync, running, _, ends = sync_jobs()
        sync.start((7, len, ("ab",), None))
        sync.close(None)
        assert not ends.send.called
        call_of(running)
        sync.close(None)
        assert [c.args[0].error for c in ends.send.call_args_list] == [None]

    def test_closed_with_an_error_the_jobs_not_begun_end_as_stopped(self) -> None:
        """The worker's stop: a job whose call has not begun never runs,
        and the end carries the stop."""
        sync, _, events, ends = sync_jobs()
        stop = StoppedError("task stopped")
        sync.start((7, len, ("ab",), None))
        sync.close(stop)
        assert reported(events) == [(7, None, StoppedError)]
        assert [c.args[0].error for c in ends.send.call_args_list] == [stop]


async def acoroutine() -> None:
    """A coroutine function, for a job a policy put on the sync lane."""


def followed(sync: _SyncJobs) -> MagicMock:
    """Start a coroutine job, 7, on *sync*; returns the spawner its follower
    was spawned on, which runs nothing."""
    spawner = MagicMock()
    with patch.object(worker, "this_task", return_value=spawner):
        sync.start((7, acoroutine, (), None))
    return spawner


def follow(sync: _SyncJobs, *, cancelled: bool) -> None:
    """Run job 7's follower on a loop, awaiting a job that never ends; with
    *cancelled*, cancel the follower as it awaits, else run it to its first
    step only."""

    async def run() -> None:
        job = asyncio.get_running_loop().create_future()
        follower = asyncio.ensure_future(sync._follow(7, cast(Any, job)))  # Private
        await asyncio.sleep(0)  # a yield: the follower takes its first step
        if not cancelled:
            assert follower.done()
            return
        follower.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await follower

    asyncio.run(run())


class TestFollowedJobs:
    def test_a_follower_cancelled_as_it_awaits_still_counts_its_job(self) -> None:
        """Its own cancel ends it before the job does: the job is counted as
        ended all the same, so the end goes once the sync jobs are closed."""
        sync, _, _, ends = sync_jobs()
        followed(sync)
        follow(sync, cancelled=True)
        sync.close(None)
        assert [c.args[0].error for c in ends.send.call_args_list] == [None]

    def test_the_workers_stop_ends_a_job_whose_follower_has_not_begun(self) -> None:
        """A follower whose stop comes before its first step is never run:
        the stop ends its job as stopped, and the follower, if it runs after
        all, finds the job ended and reports nothing more."""
        sync, _, events, ends = sync_jobs()
        followed(sync)
        stop = StoppedError("task stopped")
        sync.close(stop)
        assert reported(events) == [(7, None, StoppedError)]
        assert [c.args[0].error for c in ends.send.call_args_list] == [stop]
        follow(sync, cancelled=False)
        assert len(events.send.call_args_list) == 1

    def test_closed_with_an_error_a_job_whose_follower_has_not_begun_is_cancelled(
        self,
    ) -> None:
        """Ended as stopped, its task is not left running: the control Chan
        closed without the worker's stop does not stop it."""
        sync, running, events, _ = sync_jobs()
        followed(sync)
        sync.close(RuntimeError("the control Chan was closed"))
        assert running.cancel.mock_calls == [call(7)]
        assert reported(events) == [(7, None, StoppedError)]

    def test_a_follower_the_runtime_refuses_cancels_its_job(self) -> None:
        """The job, started, is not left running once reported as failed."""
        sync, running, events, _ = sync_jobs()
        spawner = MagicMock()
        spawner.spawn.side_effect = RuntimeError("no more tasks")
        with patch.object(worker, "this_task", return_value=spawner):
            sync.start((7, acoroutine, (), None))
        assert running.spawn.return_value.cancel.mock_calls == [call()]
        assert reported(events) == [(7, None, RuntimeError)]


class Records(SchedulerHooks):
    """Keeps the WorkerInfo its shutdown is called with."""

    def __init__(self) -> None:
        self.ending: WorkerInfo | None = None

    def on_worker_shutdown(self, worker: WorkerInfo) -> None:
        self.ending = worker


class TestWork:
    def test_a_stop_set_as_the_runners_ended_is_stopping(self) -> None:
        """Runners that drained closed lanes end without the stop, which may
        be set by then: the shutdown hook is told it is stopping."""
        hooks = Records()
        me = MagicMock(token=stopped())
        with (
            patch.object(worker, "this_task", return_value=me),
            patch.object(worker, "_serve", return_value=None),
        ):
            worker.work(1, MagicMock(), MagicMock(), MagicMock(), 1, hooks, False)
        assert hooks.ending is not None and hooks.ending.stopping
