# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Scheduler whose task runs on the loop, on a thread of its own, or in a
process of its own: the same to its callers, except at its kill: a thread is
lost at once, and a process's workers and tasks are ended after its wait()
returns."""

from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    NotRunningError,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerLane,
    SchedulerLoad,
    SchedulerPolicy,
    Scope,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    this_task,
)
from appinfra.runtime.core.process import _ProcessTask
from appinfra.runtime.core.thread import _ThreadTask
from appinfra.runtime.scheduler.dispatcher import Dispatcher
from appinfra.runtime.scheduler.stub import Stub
from tests.helpers.runtime import local_config
from tests.integration.runtime.test_scheduler import (
    DUE,
    apid,
    dispatched_by,
    drain,
    fails,
    held,
    held_deaf_to_its_stop,
    hold_loop,
    pid,
    until,
    until_stopped,
)
from tests.integration.runtime.test_scheduler_subjobs import spawns

KINDS = [TaskKind.LOOP, TaskKind.THREAD, TaskKind.PROCESS]


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each worker."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.cancel(DUE).join()


def one_worker(rt: Runtime, kind: TaskKind) -> Scheduler:
    return Scheduler(rt, SchedulerPolicy(max_workers=1), kind=kind)


def owns_a_scheduler(rt: Runtime, kind: TaskKind, made: Chan[Scheduler]) -> None:
    """Make one in a scope of this task, left open, and wait for the stop."""
    policy = SchedulerPolicy(max_workers=1)
    made.send(Scheduler(rt, policy, scope=Scope(this_task()), kind=kind))
    this_task().stop.wait(DUE)


class UnrebuiltError(Exception):
    """Pickles, but does not unpickle: its args do not rebuild it."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def takes(_: object) -> int:
    return os.getpid()


class FailsPlacing(SchedulerPolicy):
    def place(self, lane: object, load: object) -> int | None:
        raise ValueError("place failed")


class CheckTimeoutError(TimeoutError):
    """A policy's own error that happens to be a TimeoutError."""


class FailsPlacingBesideABusyOne(SchedulerPolicy):
    """Places a task on an idle worker, and fails placing one beside a task
    already running."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        if any(w.busy for w in load.shared):
            raise ValueError("place failed")
        return super().place(lane, load)


class TimesOutChecking(SchedulerPolicy):
    """Its first check raises; it checks as the default after that, so a
    scheduler that swallowed the error serves on. Read by the scheduler's
    task alone, and pickled to one in a process of its own."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        object.__setattr__(self, "_raised", [])

    def next_check(self, load: SchedulerLoad) -> float | None:
        raised: list[bool] = object.__getattribute__(self, "_raised")
        if not raised:
            raised.append(True)
            raise CheckTimeoutError("next_check failed")
        return super().next_check(load)


@pytest.mark.parametrize("kind", KINDS)
class TestEachKind:
    def test_it_is_a_task_of_that_kind(self, rt: Runtime, kind: TaskKind) -> None:
        sched = one_worker(rt, kind)
        assert isinstance(sched, Task) and sched.kind is kind

    def test_jobs_of_both_lanes_run_in_a_worker(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        sched = one_worker(rt, kind)
        here = os.getpid()
        assert sched.spawn(pid).wait(DUE) != here
        assert sched.spawn(apid).wait(DUE) != here

    def test_a_jobs_error_is_raised_by_its_wait(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        with pytest.raises(ValueError, match="boom"):
            one_worker(rt, kind).spawn(fails).wait(DUE)

    def test_an_argument_that_does_not_unpickle_fails_its_task(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """What unpickling it raised is the task's error, and its slot is free."""
        policy = SchedulerPolicy(max_workers=1, sync_slots=1)
        sched = Scheduler(rt, policy, kind=kind)
        with pytest.raises(TypeError, match="code"):
            sched.spawn(takes, UnrebuiltError("m", 1)).wait(DUE)
        assert sched.spawn(pid).wait(DUE) != os.getpid()

    def test_failed_it_refuses_a_spawn_while_it_drains(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """Its policy fails while a task that ignores its stop runs: as the
        task that failed ends, spawn() raises, though it has not ended yet."""
        policy = FailsPlacingBesideABusyOne(max_workers=1, sync_slots=2)
        sched = Scheduler(rt, policy, kind=kind)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            sched.spawn(held_deaf_to_its_stop, report, gate)
            drain(report, 1)
            with pytest.raises(ValueError, match="place failed"):
                sched.spawn(pid).wait(DUE)
            assert sched.alive()  # draining: its worker's task ignores its stop
            with pytest.raises(NotRunningError):
                sched.spawn(pid)
        finally:
            gate.close()

    def test_failed_its_tasks_end_as_cancelled(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """TaskDone.cancelled is set for the one waiting, which fails with the
        policy's error, and for the one running, which returns all the same."""
        policy = FailsPlacingBesideABusyOne(max_workers=1, sync_slots=2)
        sched = Scheduler(rt, policy, kind=kind)
        report, gate = Chan[int](None), Chan[None](0)
        ran, waited = Chan[TaskDone](1), Chan[TaskDone](1)
        try:
            sched.spawn(held_deaf_to_its_stop, report, gate, done=ran)
            drain(report, 1)
            sched.spawn(pid, done=waited)
            end = waited.recv(timeout=DUE)
            assert isinstance(end.error, ValueError) and end.cancelled
        finally:
            gate.close()
        end = ran.recv(timeout=DUE)
        assert end.error is None and end.cancelled

    def test_a_jobs_own_spawn_is_a_job_of_the_scheduler(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """The one worker runs its sub-job too, in the slot the parent gives
        back as it waits; the main process would run a task of the runtime's."""
        sched = one_worker(rt, kind)
        parent, sub = sched.spawn(spawns, Target.SCHED).wait(DUE)
        assert parent == sub

    def test_cancelled_it_ends_once_its_workers_have_and_refuses_jobs(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        sched = one_worker(rt, kind)
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert sched.cancel().wait(DUE) is None
        assert sched.load().workers == ()
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)

    def test_a_job_running_as_it_stops_is_told_and_ends(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        sched = one_worker(rt, kind)
        report: Chan[int] = Chan(None)
        task = sched.spawn(held, report, Chan(0))
        drain(report, 1)
        sched.cancel()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert sched.join(DUE)

    def test_in_a_scope_it_stops_with_the_scope(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        scope = Scope(rt)
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), scope=scope, kind=kind)
        assert scope.tasks == (sched,)
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert scope.cancel().join(DUE)
        assert not sched.alive()

    @pytest.mark.parametrize("stop", [Task.cancel, Task.kill])
    def test_in_a_scope_of_a_task_it_stops_with_that_task(
        self, rt: Runtime, kind: TaskKind, stop: Callable[[Task], Task]
    ) -> None:
        """The scope left open, so that only the owner's stop reaches it."""
        made: Chan[Scheduler] = Chan(1)
        owner = rt.spawn(owns_a_scheduler, rt, kind, made)
        sched = made.recv(DUE)
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert stop(owner).join(DUE)
        assert sched.join(DUE)
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)

    def test_its_kill_kills_the_worker_of_a_job_that_ignores_its_stop(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """Its kill is its workers' too, whatever it does to its own task:
        the job ends, and no worker is left."""
        sched = one_worker(rt, kind)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            task = sched.spawn(held_deaf_to_its_stop, report, gate)
            (worker_pid,) = drain(report, 1)
            sched.kill()
            with pytest.raises(StoppedError):
                task.wait(DUE)
            # Its process too, not its load alone: a scheduler in a process of
            # its own reports no worker once that process has ended
            until(lambda: not alive(worker_pid) and sched.load().workers == ())
        finally:
            gate.close()

    def test_failed_its_wait_raises_what_its_jobs_end_with(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        sched = Scheduler(rt, FailsPlacing(max_workers=1), kind=kind)
        with pytest.raises(ValueError, match="place failed"):
            sched.spawn(pid).wait(DUE)
        with pytest.raises(ValueError, match="place failed"):
            sched.wait(DUE)

    def test_a_policy_check_that_raises_a_timeout_fails_it(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """A policy's error fails the scheduler, whatever its type: not taken
        for the end of its own wait for an event."""
        sched = Scheduler(rt, TimesOutChecking(max_workers=1), kind=kind)
        with pytest.raises(CheckTimeoutError, match="next_check failed"):
            sched.wait(DUE)


class TestOnAThread:
    def test_a_held_loop_does_not_hold_it(self, rt: Runtime) -> None:
        sched = one_worker(rt, TaskKind.THREAD)
        assert sched.spawn(pid).wait(DUE) != os.getpid()  # its worker is ready
        release = hold_loop(rt)
        try:
            assert sched.spawn(pid).wait(DUE) != os.getpid()
        finally:
            release.set()

    def test_killed_it_is_lost_as_a_thread_is_and_still_ends_its_jobs(
        self, rt: Runtime
    ) -> None:
        """A kill labels a thread lost, and does no more to it: its call runs
        on, kills its workers and settles its jobs."""
        sched = one_worker(rt, TaskKind.THREAD)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            task = sched.spawn(held_deaf_to_its_stop, report, gate)
            drain(report, 1)
            sched.cancel()
            assert not sched.join(0)  # the job ignores its stop: still draining
            assert sched.kill().lost
            with pytest.raises(StoppedError):
                task.wait(DUE)
        finally:
            gate.close()

    def test_a_shutdown_past_its_timeout_loses_it_and_still_ends_its_jobs(
        self, rt: Runtime
    ) -> None:
        """The shutdown's hard stop is a kill: lost, as a thread is, its call
        runs on, kills its workers and ends the job that ignores its stop."""
        sched = one_worker(rt, TaskKind.THREAD)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            task = sched.spawn(held_deaf_to_its_stop, report, gate)
            drain(report, 1)
            rt.cancel(0).join()
            assert sched.lost
            with pytest.raises(StoppedError):
                task.wait(DUE)
        finally:
            gate.close()

    def test_killed_after_its_drain_failed_it_still_kills_its_workers(
        self, rt: Runtime
    ) -> None:
        """Its events no longer handled, it waits for its workers' Tasks: a
        kill reaches it there too, and its jobs end with what it failed with."""
        gate: Chan[None] = Chan(0)

        class FailsDraining(Dispatcher):
            def _shut_down(self, error: BaseException) -> None:  # Private
                super()._shut_down(error)
                gate.close()  # the first job's end comes after it, while draining

            def _on(self, event: Any) -> None:  # Private: each worker event
                if self.down:
                    raise ValueError("drain failed")
                super()._on(event)

        policy = SchedulerPolicy(max_workers=1, sync_slots=2)
        sched = dispatched_by(FailsDraining)(rt, policy, kind=TaskKind.THREAD)
        report: Chan[int] = Chan(None)
        never: Chan[None] = Chan(0)
        try:
            sched.spawn(held_deaf_to_its_stop, report, gate)
            deaf = sched.spawn(held_deaf_to_its_stop, report, never)
            drain(report, 2)
            (worker,) = sched._dispatcher._fleet.workers.values()  # Private
            sched.cancel()
            until(lambda: sched._dispatcher._failure is not None)  # Private
            assert worker.task.alive()  # the second job ignores its stop
            sched.kill()
            assert worker.task.join(DUE)
            with pytest.raises(ValueError, match="drain failed"):
                deaf.wait(DUE)
        finally:
            never.close()

    def test_killed_before_its_thread_starts_its_jobs_still_end(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its call never runs then, and its kill ends it as stopped, not
        lost: a job it never took ends all the same, as stopped."""
        started = threading.Event()
        run = _ThreadTask._run

        def held_at_start(t: _ThreadTask) -> None:
            if t.name == "sched":
                started.wait(DUE)  # as a thread the OS has not run yet
            run(t)

        monkeypatch.setattr(_ThreadTask, "_run", held_at_start)
        sched = one_worker(rt, TaskKind.THREAD)
        task = sched.spawn(pid)
        try:
            killed = sched.kill()
            with pytest.raises(StoppedError):
                killed.wait(DUE)
            assert not killed.lost
        finally:
            started.set()  # a failure above leaves no thread held
        with pytest.raises(StoppedError):
            task.wait(DUE)


@pytest.mark.parametrize("kind", KINDS)
def test_at_trace_level_its_log_lines_are_accepted(kind: TaskKind) -> None:
    """Every decision is logged at trace: none uses a key the logger refuses,
    which would fail the scheduler."""
    lg = LoggerFactory.create_root(LogConfig.from_params(level="trace"))
    with Runtime(lg, local_config()) as runtime:
        sched = one_worker(runtime, kind)
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert sched.spawn(pid, target=Target.ISOLATED).wait(DUE) != os.getpid()


def test_a_kind_it_does_not_run_as_is_refused(rt: Runtime) -> None:
    with pytest.raises(ValueError, match="not as 'thread'"):
        Scheduler(rt, kind="thread")  # type: ignore[arg-type]  # Refused


class NeverPickles(SchedulerPolicy):
    def __reduce__(self) -> Any:
        raise TypeError("no pickle")


class HoldsAChan(SchedulerPolicy):
    """A policy with a Chan of its caller's, as one reporting its decisions."""

    def __init__(self, said: Chan[int], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        object.__setattr__(self, "_said", said)


def alive(pid: int) -> bool:
    """True while process *pid* exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def process_of(sched: Scheduler) -> int:
    """The pid of a process-kind scheduler's own process, once it has run."""
    process = sched.process
    assert process is not None
    pid = process.detail().pid
    assert pid is not None
    return pid


class HeldStandIn:
    """Holds the stand-in's thread before the next event it passes on, once
    *holding* is set, until *release* is."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.holding, self.held_at, self.release = (threading.Event() for _ in "abc")
        passes = Stub._pass

        def held_passing(stub: Stub, *args: Any) -> None:
            if self.holding.is_set():
                self.held_at.set()
                self.release.wait(DUE)
            passes(stub, *args)

        monkeypatch.setattr(Stub, "_pass", held_passing)


class TestInAProcess:
    def test_a_task_cancelled_before_its_job_is_handed_over_is_never_sent(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cancel sets the Task's stop while the stand-in's thread is held
        before the SUBMIT: it sees the stop there, and sends the job nowhere."""
        held = HeldStandIn(monkeypatch)
        sched = one_worker(rt, TaskKind.PROCESS)
        sched.spawn(pid).wait(DUE)  # its worker is up and idle
        report: Chan[int] = Chan(None)
        held.holding.set()
        try:
            task = sched.spawn(until_stopped, report)
            assert held.held_at.wait(DUE)
            task.cancel()
        finally:
            held.release.set()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert len(report) == 0  # the job never ran

    def test_a_job_handed_over_as_its_process_is_killed_ends_as_stopped(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its SUBMIT's send fails as the link closes: the job ends as the
        others left do, not with the link's error."""
        held = HeldStandIn(monkeypatch)
        sched = one_worker(rt, TaskKind.PROCESS)
        sched.spawn(pid).wait(DUE)
        held.holding.set()
        try:
            task = sched.spawn(pid)
            assert held.held_at.wait(DUE)
            sched.kill()
            assert sched.join(DUE)
        finally:
            held.release.set()
        with pytest.raises(StoppedError):
            task.wait(DUE)

    def test_an_outcome_on_its_way_back_as_its_process_is_killed_is_kept(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A job's outcome waits behind a held SUBMIT as the process is killed:
        the job ends with it, and only the job never handed over as stopped."""
        held_in = HeldStandIn(monkeypatch)
        policy = SchedulerPolicy(max_workers=1, sync_slots=2)
        sched = Scheduler(rt, policy, kind=TaskKind.PROCESS)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            ran = sched.spawn(held, report, gate)
            (worker_pid,) = drain(report, 1)
            held_in.holding.set()
            never_sent = sched.spawn(pid)
            assert held_in.held_at.wait(DUE)
            gate.close()  # the first job returns: its outcome queues behind
            until(lambda: len(sched._events) >= 1)  # Private: the caller's events
            sched.kill()
            assert sched.join(DUE)
        finally:
            gate.close()
            held_in.release.set()
        assert ran.wait(DUE) == worker_pid
        with pytest.raises(StoppedError):
            never_sent.wait(DUE)

    def test_a_shutdown_past_its_timeout_kills_it_and_ends_its_jobs(
        self, rt: Runtime
    ) -> None:
        """The shutdown's hard stop kills its process: the job that ignores
        its stop ends, and its worker is killed."""
        sched = one_worker(rt, TaskKind.PROCESS)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            task = sched.spawn(held_deaf_to_its_stop, report, gate)
            (worker_pid,) = drain(report, 1)
            rt.cancel(0).join()
            with pytest.raises(StoppedError):
                task.wait(DUE)
            until(lambda: not alive(worker_pid))
        finally:
            gate.close()

    def test_killed_before_its_process_starts_its_jobs_still_end(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its process is killed as it starts: a job it never took ends all
        the same, as stopped."""
        started = threading.Event()
        start = _ProcessTask._start

        def held_at_start(t: _ProcessTask) -> None:
            if t.name == "sched":
                started.wait(DUE)  # as a child not started yet
            start(t)

        monkeypatch.setattr(_ProcessTask, "_start", held_at_start)
        sched = one_worker(rt, TaskKind.PROCESS)
        task = sched.spawn(pid)
        try:
            sched.kill()
        finally:
            started.set()  # a failure above leaves no starter held
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert sched.join(DUE)

    def test_its_load_is_reported_to_its_caller(self, rt: Runtime) -> None:
        sched = one_worker(rt, TaskKind.PROCESS)
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        until(lambda: len(sched.load().workers) == 1)

    def test_its_jobs_run_in_neither_its_process_nor_its_callers(
        self, rt: Runtime
    ) -> None:
        sched = one_worker(rt, TaskKind.PROCESS)
        ran_in = sched.spawn(pid).wait(DUE)
        assert ran_in not in (os.getpid(), process_of(sched))

    def test_its_process_killed_its_jobs_end_and_no_worker_is_left(
        self, rt: Runtime
    ) -> None:
        """Its process gone without a drain, its caller's side ends what was
        under it: the job with the scheduler's error, the worker killed."""
        sched = one_worker(rt, TaskKind.PROCESS)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            task = sched.spawn(held_deaf_to_its_stop, report, gate)
            (worker_pid,) = drain(report, 1)
            os.kill(process_of(sched), signal.SIGKILL)
            with pytest.raises(ProcessExitError):
                task.wait(DUE)
            until(lambda: not alive(worker_pid))
        finally:
            gate.close()

    def test_a_policy_holding_a_chan_crosses_to_its_process(self, rt: Runtime) -> None:
        said: Chan[int] = Chan(None)
        policy = HoldsAChan(said, max_workers=1)
        sched = Scheduler(rt, policy, kind=TaskKind.PROCESS)
        assert sched.spawn(pid).wait(DUE) != os.getpid()

    def test_a_policy_that_does_not_pickle_fails_it(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What pickling it raised is the scheduler's error, and its jobs'."""
        started = threading.Event()
        start = _ProcessTask._start

        def held_at_start(t: _ProcessTask) -> None:
            if t.name == "sched":
                started.wait(DUE)  # the policy is pickled as it starts
            start(t)

        monkeypatch.setattr(_ProcessTask, "_start", held_at_start)
        sched = Scheduler(rt, NeverPickles(), kind=TaskKind.PROCESS)
        try:
            task = sched.spawn(pid)
        finally:
            started.set()  # a failure above leaves no starter held
        with pytest.raises(TypeError, match="no pickle"):
            sched.wait(DUE)
        with pytest.raises(TypeError, match="no pickle"):
            task.wait(DUE)
