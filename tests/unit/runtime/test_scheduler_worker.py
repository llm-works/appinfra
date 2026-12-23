# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler worker's wait for its runners, its control loop, its sync jobs
and what its shutdown hook is told, on channels that only answer recv() or
iteration and a patched task: no process or thread is started, and a loop
only to run a job's follower."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Coroutine
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from appinfra.runtime import StoppedError, StopSignal, TaskDone, TaskLostError
from appinfra.runtime.chan.chan import pickled
from appinfra.runtime.core.callables import _async_callable
from appinfra.runtime.core.cancel.timeout import Flat
from appinfra.runtime.scheduler import worker
from appinfra.runtime.scheduler.worker import (
    CANCEL,
    CLOSE,
    FORGET,
    JOB,
    KILL,
    Job,
    _control,
    _Runners,
    _Running,
    _SyncJobs,
    _wait_for,
)
from tests.helpers.reach import context

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


# The calls of the jobs made here, by key: a mock does not pickle, its key does
_CALLS: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []


def _kept_call(key: int) -> tuple[Callable[..., Any], tuple[Any, ...]]:
    return _CALLS[key]


class _Kept:
    """Pickles as its key in _CALLS, and restores as the call kept there."""

    def __init__(self, key: int) -> None:
        self.key = key

    def __reduce__(self) -> tuple[Any, ...]:
        return (_kept_call, (self.key,))


def job_of(fn: Callable[..., Any], *args: Any, jid: int = 7) -> Job:
    """Job *jid*, a call of *fn* with *args*."""
    _CALLS.append((fn, args))
    call = pickled(_Kept(len(_CALLS) - 1))
    coroutine = _async_callable(fn)
    return Job(jid, call, coroutine, lg_suffix=None, name=None, task_id=jid, scope=None)


def end(error: BaseException | None = None) -> TaskDone:
    """A runner's end as it comes on the channel, with *error* or none."""
    return TaskDone(task_id=1, name=None, result=None, error=error)


def running() -> StopSignal:
    """The stop of a worker nothing has stopped."""
    return StopSignal()


def stopped() -> StopSignal:
    """The stop of a worker told to stop."""
    stop = StopSignal()
    stop.set()
    return stop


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


def runners_ending(ends: int) -> MagicMock:
    """Runners that _wait_for() has *ends* ends to wait for, the sync jobs'
    one included."""
    return MagicMock(spec=_Runners, count=ends - 1)


def wait_for(chan: MagicMock, ends: int, stop: StopSignal) -> StoppedError | None:
    """_wait_for() with the control task's id, its sync jobs a mock."""
    sync = MagicMock(spec=_SyncJobs)
    return _wait_for(chan, runners_ending(ends), stop, CONTROL_ID, sync)


class TestWaitFor:
    def test_the_control_tasks_end_closes_the_sync_jobs_uncounted(self) -> None:
        """Its end comes even if the worker's stop came before its call: it
        closes the sync jobs with that stop, and the wait goes on for the
        sync jobs' own end, counted as a runner's."""
        stop = StoppedError("the control task was stopped")
        chan = ended(control_end(stop), end(StoppedError("the sync jobs stopped")))
        sync = MagicMock(spec=_SyncJobs)
        returned = _wait_for(chan, runners_ending(1), stopped(), CONTROL_ID, sync)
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
        assert _wait_for(chan, runners_ending(1), running(), CONTROL_ID, sync) is None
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

    def test_a_runner_added_meanwhile_is_waited_for_too(self) -> None:
        runners = runners_ending(1)

        def ends_once_it_added_one() -> TaskDone:
            runners.count = 1
            return end()

        chan = MagicMock()
        chan.recv.side_effect = ends_once_it_added_one
        sync = MagicMock(spec=_SyncJobs)
        assert _wait_for(chan, runners, running(), CONTROL_ID, sync) is None
        assert chan.recv.call_count == 2


class TestRunners:
    def test_one_is_added_only_when_none_is_left_to_take_a_job(self) -> None:
        """Two runners, three jobs that run on: the second job takes the last
        runner, so a third is added for the third job, and a fourth then."""
        taken: list[int] = []

        async def run() -> None:
            lane: asyncio.Queue[int] = asyncio.Queue()
            spawned: list[asyncio.Task[None]] = []
            me = MagicMock()
            me.spawn = lambda fn, **_: spawned.append(asyncio.ensure_future(fn()))
            chan = MagicMock(arecv=lambda stop: lane.get())
            runners = _Runners(me, chan, MagicMock(), MagicMock(), MagicMock())

            async def runs_on(job: Any, events: Any, running: Any) -> None:
                taken.append(runners.count)
                await asyncio.Future()

            with patch.object(worker, "_run_job", runs_on):
                runners.start(2)
                for jid in range(3):
                    lane.put_nowait(jid)
                for _ in range(1000):  # yields: the runners take the jobs
                    if len(taken) == 3:
                        break
                    await asyncio.sleep(0)
            for task in spawned:
                task.cancel()

        with patch.object(worker, "this_task", return_value=MagicMock()):
            asyncio.run(run())
        assert taken == [2, 3, 4]


def stopped_after(*messages: tuple[str, Any]) -> MagicMock:
    """A control channel that gives *messages*, then the worker's stop ends
    the wait for the next."""
    control = MagicMock()
    control.recv.side_effect = [*messages, StoppedError("task stopped")]
    return control


def control_loop(control: MagicMock, jobs: MagicMock, sync: MagicMock) -> None:
    """Run the control loop as the worker's control task does."""
    with patch.object(worker, "this_task", return_value=MagicMock(stop=running())):
        _control(control, jobs, sync)


def controlled(*messages: tuple[str, Any], begun: bool = True) -> tuple[Any, Any]:
    """Run the control loop over *messages* until the worker's stop; returns
    what it called on the running jobs and on the sync ones. *begun* is
    whether the calls of the jobs it is told to stop have begun."""
    running, sync = MagicMock(spec=_Running), MagicMock(spec=_SyncJobs)
    sync.drop.return_value = not begun
    with pytest.raises(StoppedError, match="task stopped"):
        control_loop(stopped_after(*messages), running, sync)
    return running, sync


class TestControl:
    def test_it_cancels_the_jobs_asked_for_until_the_workers_stop(self) -> None:
        """The control loop cancels each job it is told to, and the worker's
        stop ends it: the jobs running then stop with the worker,
        not through the control loop."""
        ctx = context(Flat(2.0))
        running, _ = controlled((CANCEL, (7, ctx)))
        assert running.mock_calls == [call.cancel(7, ctx)]

    def test_it_hard_stops_a_job_asked_for(self) -> None:
        running, _ = controlled((KILL, 7))
        assert running.mock_calls == [call.kill(7)]

    def test_a_sync_job_not_begun_is_dropped_not_stopped(self) -> None:
        """A cancel or a kill of a sync job whose call has not begun ends
        the job there: its task, which then never calls it, is left alone."""
        running, sync = controlled((CANCEL, (7, None)), (KILL, 8), begun=False)
        assert sync.drop.mock_calls == [call(7), call(8)]
        assert running.mock_calls == []

    def test_a_message_of_an_unknown_kind_fails_it(self) -> None:
        """Never taken for a cancel: no job is stopped for it."""
        running, sync = MagicMock(spec=_Running), MagicMock(spec=_SyncJobs)
        sync.drop.return_value = False
        with pytest.raises(ValueError, match="ping"):
            control_loop(stopped_after(("ping", 7)), running, sync)
        assert running.mock_calls == []
        assert sync.drop.mock_calls == []

    def test_it_starts_the_sync_jobs_sent_and_closes_when_told(self) -> None:
        job = job_of(len, "ab")
        _, sync = controlled((JOB, job), (CLOSE, None))
        assert sync.mock_calls == [call.start(job), call.close(None)]

    def test_it_forgets_a_job_told_to_stop_once_it_has_ended(self) -> None:
        """Not a stop: no sync job is dropped for it."""
        running, sync = controlled((CANCEL, (7, None)), (FORGET, 7))
        assert running.mock_calls == [call.cancel(7, None), call.forget(7)]
        assert sync.drop.mock_calls == [call(7)]


class TestRunning:
    @pytest.mark.parametrize("stop", ["cancel", "kill"])
    def test_a_stop_that_came_after_its_job_ended_is_forgotten(self, stop: str) -> None:
        """The stop of a job no runner has is kept for when one takes it; the
        job had ended, so none does, and forget() drops it."""
        running = _Running(MagicMock(), MagicMock(), "worker")
        if stop == "cancel":
            running.cancel(7, None)
        else:
            running.kill(7)
        running.forget(7)
        assert not running.take_cancel(7)

    def test_one_forgotten_before_it_came_is_not_kept_either(self) -> None:
        """A forget for a job with no stop kept is nothing."""
        running = _Running(MagicMock(), MagicMock(), "worker")
        running.forget(7)
        assert not running.take_cancel(7)


def sync_jobs() -> tuple[_SyncJobs, MagicMock, MagicMock, MagicMock]:
    """A worker's sync jobs over mocks: the running jobs, which start no
    task, the events channel and the one the end is sent on."""
    running, events, ends = MagicMock(spec=_Running), MagicMock(), MagicMock()
    return _SyncJobs(running, events, ends), running, events, ends


def call_of(running: MagicMock, *, stop_set: bool = False) -> None:
    """Make the call the last started job's task would, on its thread, its
    stop set if *stop_set*."""
    _, fn, args = running.spawn.call_args.args
    task = MagicMock()
    task.stop = stopped() if stop_set else StopSignal()
    with patch.object(worker, "this_task", return_value=task):
        fn(*args)


def reported(events: MagicMock) -> list[tuple[Any, ...]]:
    """The outcomes sent so far: (job id, result, the error's type)."""
    sent = [c.args[0] for c in events.send.call_args_list]
    return [(jid, result, type(error)) for _, jid, result, error in sent]


def messages(events: MagicMock) -> list[str]:
    """The messages of the errors sent so far."""
    sent = [c.args[0] for c in events.send.call_args_list]
    return [str(error) for _, _, _, error in sent if error is not None]


class TestSyncJobs:
    def test_its_errors_name_no_id(self) -> None:
        """The job's id is the scheduler's, not its Task's: the errors its
        Task ends with leave it out."""
        sync, running, events, _ = sync_jobs()
        sync.start(job_of(MagicMock()))
        assert sync.drop(7)
        sync.start(job_of(MagicMock(), jid=8))
        call_of(running, stop_set=True)
        assert messages(events) == ["the task was cancelled", "the task was stopped"]

    def test_a_jobs_call_reports_its_result(self) -> None:
        sync, running, events, _ = sync_jobs()
        sync.start(job_of(len, "ab"))
        call_of(running)
        assert reported(events) == [(7, 2, type(None))]
        assert running.finish.mock_calls == [call(7)]

    def test_a_job_stopped_before_its_call_begins_is_not_called(self) -> None:
        """Its stop came first: it ends as stopped, its function never
        called, though its task claimed it before the stop's close did."""
        sync, running, events, _ = sync_jobs()
        fn = MagicMock()
        sync.start(job_of(fn))
        call_of(running, stop_set=True)
        assert fn.mock_calls == []
        assert reported(events) == [(7, None, StoppedError)]

    def test_a_jobs_call_reports_what_it_raised(self) -> None:
        sync, running, events, _ = sync_jobs()
        sync.start(job_of(len, 5))
        call_of(running)
        assert reported(events) == [(7, None, TypeError)]

    def test_a_job_the_runtime_refuses_fails_with_why(self) -> None:
        sync, running, events, _ = sync_jobs()
        running.spawn.side_effect = RuntimeError("no more tasks")
        sync.start(job_of(len, "ab"))
        assert reported(events) == [(7, None, RuntimeError)]

    def test_a_job_dropped_before_its_call_never_runs(self) -> None:
        """Dropped first, the job ends as cancelled, once: its task's call,
        coming after, calls nothing and reports nothing."""
        sync, running, events, _ = sync_jobs()
        fn = MagicMock()
        sync.start(job_of(fn))
        assert sync.drop(7)
        call_of(running)
        assert not fn.called
        assert reported(events) == [(7, None, StoppedError)]

    def test_a_job_whose_call_began_is_not_dropped(self) -> None:
        sync, running, events, _ = sync_jobs()
        sync.start(job_of(len, "ab"))
        call_of(running)
        assert not sync.drop(7)
        assert not sync.drop(8)  # nor one it never had
        assert reported(events) == [(7, 2, type(None))]

    def test_closed_the_end_waits_for_the_last_job(self) -> None:
        """The end is sent once, as the last job reports: neither at the
        close with one left, nor again at a second close."""
        sync, running, _, ends = sync_jobs()
        sync.start(job_of(len, "ab"))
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
        sync.start(job_of(len, "ab"))
        sync.close(stop)
        assert reported(events) == [(7, None, StoppedError)]
        assert [c.args[0].error for c in ends.send.call_args_list] == [stop]


class TestJobsNotTold:
    """A job the main runtime may still be telling this worker of."""

    def waiting(self, sync: _SyncJobs, fn: MagicMock) -> tuple[Any, Any]:
        """Start a job of *fn*, 7, on *sync*: what tells it can be spawned, and
        the call of the task that waits for that, which returns its stop."""
        told, spawner = MagicMock(), MagicMock()
        with (
            patch.object(worker, "_not_told", return_value=told),
            patch.object(worker, "this_task", return_value=spawner),
        ):
            sync.start(job_of(fn))
        assert told.recv.mock_calls == []  # the control thread waits for none
        fn, *args = spawner.spawn.call_args.args

        def wait() -> Any:
            with patch.object(worker, "this_task") as this_task:
                fn(*args)
            return this_task.return_value.stop

        return told, wait

    def test_is_spawned_once_told_off_the_control_thread(self) -> None:
        sync, running, events, _ = sync_jobs()
        fn = MagicMock(return_value=2)
        told, wait = self.waiting(sync, fn)
        assert running.spawn.mock_calls == []
        stop = wait()
        told.recv.assert_called_once_with(stop=stop)
        call_of(running)
        assert reported(events) == [(7, 2, type(None))]

    def test_whose_wait_is_stopped_ends_with_that_unspawned(self) -> None:
        sync, running, events, _ = sync_jobs()
        told, wait = self.waiting(sync, MagicMock())
        told.recv.side_effect = StoppedError("the worker stops")
        wait()
        assert running.spawn.mock_calls == []
        assert messages(events) == ["the worker stops"]

    def test_dropped_meanwhile_never_runs_nor_stays_among_the_running(self) -> None:
        sync, running, events, _ = sync_jobs()
        fn = MagicMock()
        _, wait = self.waiting(sync, fn)
        assert sync.drop(7)
        wait()
        call_of(running)
        assert not fn.called
        assert reported(events) == [(7, None, StoppedError)]
        assert running.mock_calls[-1] == call.finish(7)  # after its spawn


async def acoroutine() -> None:
    """A coroutine function, for a job a policy put on the sync lane."""


def followed(sync: _SyncJobs) -> MagicMock:
    """Start a coroutine job, 7, on *sync*; returns the spawner its follower
    was spawned on, which runs nothing."""
    spawner = MagicMock()
    with patch.object(worker, "this_task", return_value=spawner):
        sync.start(job_of(acoroutine))
    return spawner


def follower(spawner: MagicMock) -> Coroutine[Any, Any, None]:
    """The coroutine of the follower last spawned on *spawner*."""
    fn, *args = spawner.spawn.call_args.args
    return cast(Coroutine[Any, Any, None], fn(*args))


class JobTask(asyncio.Future):  # type: ignore[type-arg]
    """A job's task as the worker awaits it: a future, lost or not."""

    lost = False


def job_task(running: MagicMock) -> JobTask:
    """On a loop: the task the follower spawns for its job, a future that
    ends once set."""
    task = JobTask()
    running.spawn.return_value = task
    return task


def end_errors(ends: MagicMock) -> list[BaseException | None]:
    """The errors the sync jobs' ends sent so far carry."""
    return [c.args[0].error for c in ends.send.call_args_list]


class TestFollowedJobs:
    def test_the_workers_stop_ends_a_job_whose_follower_has_not_begun(self) -> None:
        """A follower whose stop comes before its first step is never run:
        the stop ends its job as stopped, its task never started, and the
        follower, if it runs after all, finds the job ended."""
        sync, running, events, ends = sync_jobs()
        spawner = followed(sync)
        stop = StoppedError("task stopped")
        sync.close(stop)
        assert running.spawn.mock_calls == []
        assert running.cancel.mock_calls == []  # No task to stop
        assert reported(events) == [(7, None, StoppedError)]
        assert end_errors(ends) == [stop]
        asyncio.run(follower(spawner))
        assert running.spawn.mock_calls == []
        assert len(events.send.call_args_list) == 1

    def test_a_stop_once_the_follower_began_leaves_its_job_its_outcome(
        self,
    ) -> None:
        """The job's call may have begun: the sync jobs end only once it
        does, with what it returned."""
        sync, running, events, ends = sync_jobs()
        events.asend = AsyncMock()
        spawner = followed(sync)
        stop = StoppedError("task stopped")

        async def run() -> None:
            job = job_task(running)
            following = asyncio.ensure_future(follower(spawner))
            await asyncio.sleep(0)  # a yield: the follower begins, and awaits
            sync.close(stop)
            assert end_errors(ends) == []
            job.set_result("done")
            await asyncio.wait_for(following, DUE)

        asyncio.run(run())
        assert events.asend.mock_calls == [call((worker.DONE, 7, "done", None))]
        assert end_errors(ends) == [stop]

    @pytest.mark.parametrize("lost", [True, False])
    def test_only_a_job_whose_task_was_lost_is_reported_lost(self, lost: bool) -> None:
        """Not one that raises a TaskLostError, some other task's."""
        sync, running, events, _ = sync_jobs()
        events.asend = AsyncMock()
        spawner = followed(sync)
        error = TaskLostError(3)

        async def run() -> None:
            job = job_task(running)
            job.lost = lost
            job.set_exception(error)
            await asyncio.wait_for(follower(spawner), DUE)

        asyncio.run(run())
        report = (worker.LOST, 7) if lost else (worker.DONE, 7, None, error)
        assert events.asend.mock_calls == [call(report)]

    def test_a_follower_cancelled_as_it_awaits_still_counts_its_job(self) -> None:
        """Its own cancel ends it before the job does: the job is counted as
        ended all the same, so the end goes once the sync jobs are closed."""
        sync, running, _, ends = sync_jobs()
        spawner = followed(sync)

        async def run() -> None:
            job_task(running)
            following = asyncio.ensure_future(follower(spawner))
            await asyncio.sleep(0)  # a yield: the follower begins, and awaits
            following.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(following, DUE)

        asyncio.run(run())
        sync.close(None)
        assert end_errors(ends) == [None]

    def test_a_cancel_before_the_follower_begins_ends_its_job_unstarted(
        self,
    ) -> None:
        sync, running, events, _ = sync_jobs()
        spawner = followed(sync)
        assert sync.drop(7)
        assert reported(events) == [(7, None, StoppedError)]
        asyncio.run(follower(spawner))
        assert running.spawn.mock_calls == []

    def test_a_follower_the_runtime_refuses_fails_its_job_unstarted(self) -> None:
        sync, running, events, _ = sync_jobs()
        spawner = MagicMock()
        spawner.spawn.side_effect = RuntimeError("no more tasks")
        with patch.object(worker, "this_task", return_value=spawner):
            sync.start(job_of(acoroutine))
        assert running.spawn.mock_calls == []
        assert reported(events) == [(7, None, RuntimeError)]


def _not_restored(kind: type[BaseException]) -> None:
    raise kind("not restored")


class _NotRestored:
    """Pickles, and raises *kind* as it is restored."""

    def __init__(self, kind: type[BaseException]) -> None:
        self.kind = kind

    def __reduce__(self) -> tuple[Any, ...]:
        return (_not_restored, (self.kind,))


class TestACallThatDoesNotRestore:
    @pytest.mark.parametrize("cancelled", [False, True])
    # Not only an Exception: whatever its pickle code raises, as on the sync lane
    @pytest.mark.parametrize("kind", [ValueError, SystemExit])
    def test_fails_its_job_alone(
        self, cancelled: bool, kind: type[BaseException]
    ) -> None:
        """Its error is the job's outcome, or the cancel, should one have
        come first: either way no task is spawned."""
        running = _Running(MagicMock(), MagicMock(), "worker")
        if cancelled:
            running.cancel(7, None)
        events = MagicMock(asend=AsyncMock())
        job = Job(7, pickled(_NotRestored(kind)), False, None, None, 7, None)
        asyncio.run(worker._run_job(job, events, running))
        ((_, jid, result, error),) = [c.args[0] for c in events.asend.mock_calls]
        assert (jid, result) == (7, None)
        assert type(error) is (StoppedError if cancelled else kind)
        assert not running.take_cancel(7)


def _raised_with_notes_not_a_list() -> ValueError:
    """A ValueError as raised, whose __notes__ is a tuple."""
    try:
        error = ValueError("noted")
        error.__notes__ = ("set by hand",)  # type: ignore[assignment]
        raise error
    except ValueError as e:
        return e


class TestReport:
    def test_an_error_whose_notes_are_not_a_list_is_sent_without_the_note(
        self,
    ) -> None:
        """The note cannot be added: the error goes as it is, and that is told."""
        error = _raised_with_notes_not_a_list()
        events = MagicMock()
        with patch.object(worker, "this_task") as me:
            worker._report(events, 7, None, error)
        events.send.assert_called_once_with((worker.DONE, 7, None, error))
        assert error.__notes__ == ("set by hand",)
        me.return_value.lg.warning.assert_called_once()
