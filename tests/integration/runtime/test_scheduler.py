# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Scheduler: jobs run in worker processes, placed and scaled by a Policy;
each job's Task is waited for and cancelled here as any."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import math
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, ClassVar, cast

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import (
    Chan,
    ChanClosedError,
    NotRunningError,
    Pool,
    ProcessExitError,
    Runtime,
    Scheduler,
    SchedulerLane,
    SchedulerLoad,
    SchedulerPolicy,
    Scope,
    Spawner,
    StoppedError,
    Target,
    Task,
    TaskDone,
    TaskKind,
    TaskLostError,
    WorkerNotReadyError,
    this_task,
)
from appinfra.runtime.scheduler import dispatcher as dispatcher_module
from appinfra.runtime.scheduler import fleet as fleet_module
from appinfra.runtime.scheduler import scheduler as scheduler_module
from appinfra.runtime.scheduler.dispatcher import Dispatcher
from appinfra.runtime.scheduler.fleet import _Worker
from appinfra.runtime.scheduler.job import _Job
from appinfra.runtime.scheduler.worker import work
from tests.helpers.restore import RestoresWhereMade
from tests.helpers.runtime import local_config

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0
# What a Scheduler's own task may run as
OWN_KINDS = (TaskKind.LOOP, TaskKind.THREAD, TaskKind.PROCESS)
# Checks a policy answering 0 spins the serving loop for at most: the failure
# path. Each check waits 1 ms at least, so the passing path is far below it
SPIN_LIMIT = 10_000


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger: it is carried into each worker, which a
    mock cannot be."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.cancel(DUE).join()


def scheduler(rt: Runtime, **kwargs: Any) -> Scheduler:
    return Scheduler(rt, SchedulerPolicy(**kwargs))


def one_at_a_time(rt: Runtime) -> Scheduler:
    """One worker that runs one sync job; a second one waits in the queue."""
    return scheduler(rt, max_workers=1)


# -- jobs: module level, so a worker imports them -----------------------------


def pid() -> int:
    return os.getpid()


async def apid() -> int:
    return os.getpid()


def lg_name() -> str:
    return this_task().lg.name


async def alg_name() -> str:
    return this_task().lg.name


class PidCallable:
    """A job that is an object whose __call__ is a coroutine function."""

    async def __call__(self) -> int:
        return os.getpid()


async def ticks() -> AsyncIterator[int]:
    """An async generator function: no result for a job to end with."""
    yield 1


def held(report: Chan[int], gate: Chan[None]) -> int:
    """Report this worker's pid, then wait for the gate to close."""
    report.send(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        gate.recv(timeout=DUE, stop=this_task().stop)
    return os.getpid()


def held_deaf_to_its_stop(report: Chan[int], gate: Chan[None]) -> None:
    """As held(), its wait for the gate in an empty context: its stop does
    not end it."""
    report.send(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        contextvars.Context().run(gate.recv, DUE)


async def aheld(report: Chan[int], gate: Chan[None]) -> int:
    await report.asend(os.getpid(), timeout=DUE)
    with contextlib.suppress(ChanClosedError):
        await gate.arecv(timeout=DUE)
    return os.getpid()


def until_stopped(report: Chan[int]) -> bool:
    report.send(os.getpid(), timeout=DUE)
    return this_task().stop.wait(DUE)


def dies_once_stopped(report: Chan[int]) -> None:
    """Report this worker's pid, wait for its stop, then take the worker down
    with it: no end of the job is ever reported, only the worker's."""
    report.send(os.getpid(), timeout=DUE)
    this_task().stop.wait(DUE)
    os._exit(3)


def reports_its_stop(report: Chan[Any]) -> None:
    """Report it runs, wait for its stop, then report it is stopping, its
    last act."""
    report.send("running")
    this_task().stop.wait(DUE)
    report.send("stopping")  # unbounded: a send never waits, stopped or not


async def areturns_once_stopped(report: Chan[int]) -> str:
    """Report this worker's pid, park until cancelled, then return. The
    report is inside what handles the cancel, which may reach it there."""
    with contextlib.suppress(asyncio.CancelledError):
        await report.asend(os.getpid(), timeout=DUE)
        await asyncio.Event().wait()
    return "finished"


def fails_once_stopped(report: Chan[int]) -> None:
    """Report this worker's pid, wait for its stop, then fail with an error
    of its own."""
    report.send(os.getpid(), timeout=DUE)
    this_task().stop.wait(DUE)
    raise ValueError("failed while stopping")


def spins(report: Chan[int]) -> None:
    """Report this worker's pid, then hold its core without ever looking at
    its stop; for DUE seconds at most, the failure path."""
    report.send(os.getpid(), timeout=DUE)
    deadline = time.monotonic() + DUE
    while time.monotonic() < deadline:
        pass


def dispatched_by(dispatcher: type[Dispatcher]) -> type[Scheduler]:
    """A Scheduler class whose task runs *dispatcher*. Private: _dispatches."""
    return type("Dispatched", (Scheduler,), {"_dispatches": dispatcher})


def makes_a_scheduler(rt: Runtime, made: Chan[Scheduler]) -> None:
    """In a task: make a scheduler, hand it over, then wait to be stopped."""
    made.send(one_at_a_time(rt), timeout=DUE)
    this_task().stop.wait(DUE)


async def cancels_itself() -> None:
    """Raise CancelledError, never cancelled: the job's own error."""
    raise asyncio.CancelledError()


def fails() -> None:
    raise ValueError("boom")


def dies() -> None:
    os._exit(3)


def identity(value: Any) -> Any:
    return value


async def aidentity(value: Any) -> Any:
    return value


class _RestoresWithAnError:
    """Pickles, but unpickling it raises ValueError: int("not-an-int")."""

    def __reduce__(self) -> tuple[Any, ...]:
        return (int, ("not-an-int",))


def _time_out() -> None:
    raise TimeoutError("timed out restoring")


class _TimesOut:
    """Raises TimeoutError as it is pickled, or as it is restored."""

    def __init__(self, restoring: bool) -> None:
        self.restoring = restoring

    def __reduce__(self) -> tuple[Any, ...]:
        if self.restoring:
            return (_time_out, ())
        raise TimeoutError("timed out pickling")


class CountsPickles:
    """Counts each time it is pickled, in the process that does."""

    pickled = 0

    def __reduce__(self) -> tuple[Any, ...]:
        type(self).pickled += 1
        return (CountsPickles, ())


def _restore_here(pid: int) -> OnlyHere:
    if os.getpid() != pid:
        raise RuntimeError("restored outside its process")
    return OnlyHere(pid)


class OnlyHere:
    """Restores in the process that made it, and fails to in any other: a
    job's argument that passes the check at dispatch, then fails its worker."""

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def __reduce__(self) -> tuple[Any, ...]:
        return (_restore_here, (self.pid,))


def drain(report: Chan[int], count: int) -> list[int]:
    return [report.recv(timeout=DUE) for _ in range(count)]


def held_work(gate: Chan[None], *args: Any) -> None:
    """A worker that starts serving, and so gets ready, once a value comes on
    *gate*."""
    gate.recv(timeout=DUE)
    work(*args)


class HeldWorkers(Scheduler):
    """Workers ready only once a value comes on *gate*, one each."""

    def __init__(self, rt: Runtime, policy: SchedulerPolicy, gate: Chan[None]) -> None:
        # Private: the call each worker runs; set before the first can start
        self._worker = functools.partial(held_work, gate)
        super().__init__(rt, policy)


def own_gate_work(gates: tuple[Chan[None], ...], wid: int, *args: Any) -> None:
    """A worker that gets ready once a value comes on its own gate, the
    *wid*-th of *gates*."""
    gates[wid - 1].recv(timeout=DUE)
    work(wid, *args)


class OwnGateWorkers(Scheduler):
    """Workers each ready once a value comes on its own gate."""

    def __init__(
        self, rt: Runtime, policy: SchedulerPolicy, gates: tuple[Chan[None], ...]
    ) -> None:
        # Private: the call each worker runs; set before the first can start
        self._worker = functools.partial(own_gate_work, gates)
        super().__init__(rt, policy)


def deaf_work(hung: Chan[None], *args: Any) -> None:
    """A worker hung in its start, deaf to its stop, once it says so on
    *hung*: what only a kill ends."""
    hung.send(None, timeout=DUE)
    threading.Event().wait(DUE)
    work(*args)


class DeafWorkers(Scheduler):
    """Workers that hang in their start, deaf to their stop."""

    def __init__(self, rt: Runtime, policy: SchedulerPolicy, hung: Chan[None]) -> None:
        # Private: the call each worker runs; set before the first can start
        self._worker = functools.partial(deaf_work, hung)
        super().__init__(rt, policy)


def hold_loop(rt: Runtime) -> threading.Event:
    """Block the runtime's loop until the returned event is set; returns once
    it is blocked, so what is scheduled meanwhile runs after."""
    held, release = threading.Event(), threading.Event()

    async def hold() -> None:
        held.set()
        release.wait(DUE)  # blocks the loop on purpose

    rt.spawn(hold).detach()
    assert held.wait(DUE)
    return release


def until(predicate: Callable[[], bool], within: float = DUE) -> None:
    """Poll *predicate* until true, for *within* seconds at most: the
    deadline is the failure path. For a state change in the scheduler, which
    signals nothing outside it."""
    deadline = threading.Event()
    timer = threading.Timer(within, deadline.set)
    timer.start()
    try:
        while not predicate():
            assert not deadline.wait(0.01), "the condition never held"
    finally:
        timer.cancel()


class TestPlacement:
    def test_a_job_runs_in_a_worker_not_here(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert sched.spawn(apid).wait(DUE) != os.getpid()

    def test_an_object_whose_call_is_async_is_awaited_in_its_worker(
        self, rt: Runtime
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        assert sched.spawn(PidCallable()).wait(DUE) != os.getpid()

    def test_a_job_its_worker_refuses_fails_and_the_worker_goes_on(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        check = "appinfra.runtime.scheduler.scheduler._check_has_result"
        monkeypatch.setattr(check, lambda fn: None)  # Private: else refused here
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="async generator"):
            sched.spawn(ticks).wait(DUE)
        assert sched.spawn(apid).wait(DUE) != os.getpid()

    def test_sync_jobs_take_one_worker_each(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=3)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        tasks = [sched.spawn(held, report, gate) for _ in range(3)]
        assert len(set(drain(report, 3))) == 3
        gate.close()
        assert len({t.wait(DUE) for t in tasks}) == 3

    def test_async_jobs_take_one_worker_each_then_share(self, rt: Runtime) -> None:
        """A worker each up to max_workers: a coroutine that computes holds
        its worker's loop. Past that, they share."""
        sched = scheduler(rt, max_workers=3)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        tasks = [sched.spawn(aheld, report, gate) for _ in range(5)]
        assert len(set(drain(report, 5))) == 3
        gate.close()
        for t in tasks:
            t.wait(DUE)

    def test_jobs_past_every_slot_wait_for_one(self, rt: Runtime) -> None:
        """One worker with one sync slot: every job is taken, and those past
        the slot wait their turn; an async one has slots of its own."""
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        first = sched.spawn(held, report, gate)
        drain(report, 1)
        waiting = [sched.spawn(pid) for _ in range(5)]
        until(lambda: sched.load().queued[SchedulerLane.SYNC] == 5)
        assert sched.spawn(apid).wait(DUE)
        gate.close()
        assert {t.wait(DUE) for t in waiting} == {first.wait(DUE)}

    def test_an_isolated_job_takes_no_slot(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        first = sched.spawn(held, report, gate)
        drain(report, 1)
        assert sched.spawn(pid, target=Target.ISOLATED).wait(DUE)
        gate.close()
        first.wait(DUE)

    def test_a_pool_in_front_gets_its_slot_back(self, rt: Runtime) -> None:
        """Its spawn() waits for the one slot, as each job before has it."""
        pool = Pool(scheduler(rt, max_workers=1), limit=1)

        def five() -> list[Task]:
            return [pool.spawn(pid) for _ in range(5)]

        tasks = rt.spawn(five).wait(DUE)  # a task: spawn() takes no timeout
        assert len({t.wait(DUE) for t in tasks}) == 1


def dedicated(sched: Scheduler) -> list[Any]:
    """The workers of Target.ISOLATED jobs, as the scheduler's load shows them."""
    return [w for w in sched.load().workers if w.dedicated]


def dedicated_alive(sched: Scheduler) -> list[Any]:
    """The workers of target=Target.ISOLATED jobs whose process task has not ended yet:
    a retiring one is gone from the load at once, but stays until it exits."""
    # Private: the load omits retiring workers. Copied in one call, as the
    # runtime loop may pop a worker while this thread reads them
    workers = list(sched._dispatcher._fleet.workers.values())
    return [w for w in workers if w.dedicated_job is not None]


def gated_work(*args: Any) -> None:
    """A worker that starts serving only once the scheduler has closed it: its
    ready comes after anything done to it while it starts. A lane carries no
    job before the worker is ready, so it waits on one until it is closed."""
    async_lane = args[1]
    for _ in async_lane:  # until closed
        pass
    work(*args)


class GatedWorkers(Scheduler):
    """Workers ready only once closed, for a cancel that lands before ready."""

    _worker = staticmethod(gated_work)  # Private: the call each worker runs


def dedicated_exits(*args: Any) -> None:
    """A worker that exits before it is ready if it is a target=Target.ISOLATED job's,
    and serves as any other if shared."""
    if args[4] <= 1:  # its async slots: a dedicated worker has one at most
        os._exit(3)
    work(*args)


class DedicatedWorkersExit(Scheduler):
    """Shared workers start as usual; every dedicated one dies before ready."""

    _worker = staticmethod(dedicated_exits)  # Private: the call each worker runs

    def __init__(self, rt: Runtime, policy: SchedulerPolicy) -> None:
        # dedicated_exits() tells a dedicated worker by its one async slot: a
        # shared worker with as few would be taken for one
        assert policy.async_slots > 1, "shared workers need more than one async slot"
        super().__init__(rt, policy)


class RetiresEveryWorker(SchedulerPolicy):
    """A policy of one's own that names every worker to retire, dedicated
    ones included, and asks again every 10 ms: the scheduler retires while a
    target=Target.ISOLATED job's worker still starts, which takes far longer."""

    def retire(self, load: SchedulerLoad) -> list[int]:
        return [w.id for w in load.workers]

    def next_check(self, load: SchedulerLoad) -> float | None:
        return 0.01


class TestDeriveLg:
    """spawn(derive_lg=): the job's logger, below its worker's."""

    @pytest.mark.parametrize("fn", [lg_name, alg_name])
    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_a_job_logs_under_its_suffix_below_its_workers(
        self, rt: Runtime, fn: Callable[..., Any], target: Target
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        name = sched.spawn(fn, derive_lg="fetch", target=target).wait(DUE)
        assert re.fullmatch(r".*/worker-\d+/fetch", name), name

    def test_without_one_a_job_logs_as_its_worker(self, rt: Runtime) -> None:
        name = scheduler(rt, max_workers=1).spawn(lg_name).wait(DUE)
        assert re.fullmatch(r".*/worker-\d+", name), name

    def test_a_suffix_that_is_no_name_is_refused_at_the_spawn(
        self, rt: Runtime
    ) -> None:
        """As Runtime.spawn() refuses it: by the caller, before any worker."""
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="derive_lg must be a string"):
            sched.spawn(lg_name, derive_lg=3)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="derive_lg must not be empty"):
            sched.spawn(lg_name, derive_lg="")

    def test_a_scheduler_is_a_spawner(self, rt: Runtime) -> None:
        """Typed as one: a Pool, which takes a Spawner, takes it."""
        spawner: Spawner = scheduler(rt, max_workers=1)
        assert Pool(spawner, 1).spawn(pid).wait(DUE) > 0


def task_name() -> str | None:
    return this_task().name


async def atask_name() -> str | None:
    return this_task().name


class TestName:
    """spawn(name=): the task's name in its worker too."""

    @pytest.mark.parametrize("fn", [task_name, atask_name])
    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_a_task_has_the_name_it_was_given_in_its_worker(
        self, rt: Runtime, fn: Callable[..., Any], target: Target
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        assert sched.spawn(fn, name="render", target=target).wait(DUE) == "render"

    def test_one_given_none_has_none(self, rt: Runtime) -> None:
        assert scheduler(rt, max_workers=1).spawn(task_name).wait(DUE) is None


class TestProcessJobs:
    """spawn(target=Target.ISOLATED): a worker process of the job's own, as
    Runtime.spawn(target=Target.ISOLATED) gives a task one, outside max_workers."""

    def test_what_is_no_target_is_refused_at_the_spawn(self, rt: Runtime) -> None:
        """As Runtime.spawn() refuses it: by the caller, before any worker."""
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="target must be a Target"):
            sched.spawn(pid, target="isolated")  # type: ignore[arg-type]

    def test_a_job_is_not_local(self, rt: Runtime) -> None:
        """It runs in another process, always: LOCAL is refused."""
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(ValueError, match="LOCAL"):
            sched.spawn(pid, target=Target.LOCAL)

    def test_a_job_is_sched_unless_told(self, rt: Runtime) -> None:
        """Through a Pool too, which passes on that it was not told."""
        sched = scheduler(rt, max_workers=1)
        pids = {
            sched.spawn(pid).wait(DUE),
            sched.spawn(pid, target=Target.SCHED).wait(DUE),
            Pool(sched, 1).spawn(pid).wait(DUE),
        }
        assert len(pids) == 1 and os.getpid() not in pids

    def test_it_starts_beyond_max_workers(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        shared = sched.spawn(held, report, gate)
        (shared_pid,) = drain(report, 1)
        own = sched.spawn(pid, target=Target.ISOLATED).wait(DUE)
        assert own not in (shared_pid, os.getpid())
        gate.close()
        assert shared.wait(DUE) == shared_pid

    def test_no_other_job_is_placed_on_its_worker(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=2)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        own = sched.spawn(held, report, gate, target=Target.ISOLATED)
        (own_pid,) = drain(report, 1)
        others = [sched.spawn(aheld, report, gate) for _ in range(3)]
        assert own_pid not in drain(report, 3)
        (worker,) = dedicated(sched)
        assert [worker.free(lane) for lane in SchedulerLane] == [0, 0]
        gate.close()
        for t in [own, *others]:
            t.wait(DUE)

    def test_its_worker_exits_once_its_job_ends(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        assert sched.spawn(apid, target=Target.ISOLATED).wait(DUE) != os.getpid()
        until(lambda: not dedicated_alive(sched))

    def test_cancelled_running_its_worker_goes_with_it(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        task = sched.spawn(until_stopped, report, target=Target.ISOLATED)
        drain(report, 1)
        task.cancel()
        # It saw its stop and returned: its result, as any task's
        assert task.wait(DUE) is True
        until(lambda: not dedicated_alive(sched))

    def test_cancelled_before_ready_its_worker_ends_and_it_never_runs(
        self, rt: Runtime
    ) -> None:
        sched = GatedWorkers(rt, SchedulerPolicy(max_workers=1, min_workers=0))
        report: Chan[int] = Chan(None)
        task = sched.spawn(until_stopped, report, target=Target.ISOLATED)
        until(lambda: bool(dedicated(sched)))
        task.cancel()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        until(
            lambda: not sched._dispatcher._fleet.workers
        )  # Private: its process task has ended
        assert len(report) == 0

    def test_killed_before_ready_its_worker_ends_and_it_never_runs(
        self, rt: Runtime
    ) -> None:
        sched = GatedWorkers(rt, SchedulerPolicy(max_workers=1, min_workers=0))
        report: Chan[int] = Chan(None)
        task = sched.spawn(until_stopped, report, target=Target.ISOLATED)
        until(lambda: bool(dedicated(sched)))
        task.kill()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        until(
            lambda: not sched._dispatcher._fleet.workers
        )  # Private: its process task has ended
        assert len(report) == 0

    def test_a_policy_cannot_retire_its_worker(self, rt: Runtime) -> None:
        sched = Scheduler(rt, RetiresEveryWorker(max_workers=1, min_workers=0))
        assert sched.spawn(pid, target=Target.ISOLATED).wait(DUE) != os.getpid()

    def test_its_worker_dead_before_ready_fails_it(self, rt: Runtime) -> None:
        """Never sent, the job is in no worker's jobs: it fails all the same."""
        sched = NoWorkerStarts(rt, SchedulerPolicy(max_workers=1, min_workers=0))
        with pytest.raises(ProcessExitError):
            sched.spawn(pid, target=Target.ISOLATED).wait(DUE)

    def test_dedicated_deaths_before_ready_leave_the_scheduler_running(
        self, rt: Runtime
    ) -> None:
        """The limit on workers ending before ready is the shared workers':
        a dedicated one's death fails its job alone, however many in a row."""
        sched = DedicatedWorkersExit(rt, SchedulerPolicy(max_workers=1, min_workers=1))
        until(lambda: any(w.ready for w in sched.load().workers))
        for _ in range(3):
            with pytest.raises(ProcessExitError):
                sched.spawn(pid, target=Target.ISOLATED).wait(DUE)
        assert sched.spawn(pid).wait(DUE) != os.getpid()

    def test_its_death_fails_only_its_job(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        shared = sched.spawn(held, report, gate)
        (shared_pid,) = drain(report, 1)
        with pytest.raises(ProcessExitError):
            sched.spawn(dies, target=Target.ISOLATED).wait(DUE)
        gate.close()
        assert shared.wait(DUE) == shared_pid


class TestScaling:
    def test_min_workers_start_with_the_scheduler(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=4, min_workers=2)
        until(lambda: sum(w.ready for w in sched.load().workers) == 2)

    @pytest.mark.parametrize("minimum", [0, 1])
    def test_idle_workers_beyond_the_minimum_retire(
        self, rt: Runtime, minimum: int
    ) -> None:
        sched = scheduler(rt, max_workers=3, min_workers=minimum, idle_timeout=0.0)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        tasks = [sched.spawn(held, report, gate) for _ in range(3)]
        drain(report, 3)
        gate.close()
        for t in tasks:
            t.wait(DUE)
        until(lambda: len(sched.load().workers) == minimum)
        assert sched.spawn(pid).wait(DUE) > 0


def a_clock(monkeypatch: pytest.MonkeyPatch, now: float = 100.0) -> list[float]:
    """The dispatcher's clock for ready deadlines, set by the test: [now]."""
    clock = [now]
    monkeypatch.setattr(fleet_module, "_now", lambda: clock[0])  # Private
    return clock


class TestReadyDeadline:
    """A worker not ready within the policy's ready_timeout is killed: counted
    as one that ended before it was ready while no shared worker is ready,
    else replaced."""

    def test_three_late_in_a_row_stop_the_scheduler(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each spawn() wakes the serving task, which finds its worker late;
        the jobs fail with the deadline's error."""
        clock = a_clock(monkeypatch)
        gate: Chan[None] = Chan(None)  # never sent: no worker gets ready
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=5.0)
        sched = HeldWorkers(rt, policy, gate)
        job = sched.spawn(pid)
        workers = sched._dispatcher._fleet.workers  # Private: the live ones
        for wid in (1, 2, 3):
            until(lambda wid=wid: wid in workers)  # type: ignore[misc]
            clock[0] += 5.0
            sched.spawn(pid)  # an event: the serving task takes a turn
        with pytest.raises(
            WorkerNotReadyError, match="worker 3 was not ready within 5.0 s"
        ):
            job.wait(DUE)
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)

    def test_one_retired_before_it_is_ready_is_killed_too(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An isolated task cancelled before its worker is ready retires that
        worker: one that hangs in its start is killed all the same."""
        clock = a_clock(monkeypatch)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=5.0)
        gate: Chan[None] = Chan(None)
        sched = HeldWorkers(rt, policy, gate)
        task = sched.spawn(pid, target=Target.ISOLATED)
        workers = sched._dispatcher._fleet.workers  # Private: the live ones
        until(lambda: 1 in workers)
        task.cancel()
        until(lambda: 1 not in workers or workers[1].retiring)
        clock[0] += 5.0
        job = sched.spawn(pid)  # an event: the serving task takes a turn
        until(lambda: 1 not in workers)
        gate.send(None)  # the worker started for the job gets ready
        assert job.wait(DUE) > 0

    def test_late_ones_beside_a_ready_one_leave_it_serving(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Workers that start slowly, not ones that cannot: the scheduler goes
        on, and replaces them."""
        clock = a_clock(monkeypatch)
        gate: Chan[None] = Chan(None)
        policy = SchedulerPolicy(max_workers=2, min_workers=0, ready_timeout=5.0)
        sched = HeldWorkers(rt, policy, gate)
        report: Chan[int] = Chan(None)
        hold: Chan[None] = Chan(None)
        busy = sched.spawn(held, report, hold)
        gate.send(None)  # worker 1 gets ready, and runs it
        report.recv(timeout=DUE)
        dispatcher = sched._dispatcher  # Private: what its task runs
        job = sched.spawn(pid)
        for wid in (2, 3, 4):
            until(lambda wid=wid: wid in dispatcher._fleet.workers)  # type: ignore[misc]
            clock[0] += 5.0
            sched.spawn(pid)  # an event: the serving task takes a turn
        until(lambda: 5 in dispatcher._fleet.workers or dispatcher.down)
        assert not dispatcher.down
        gate.send(None)
        assert job.wait(DUE) > 0
        hold.close()
        assert busy.wait(DUE) > 0

    def test_late_ones_beside_a_ready_one_hold_no_task_back(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Once one was late, a task the ready worker has a slot for runs there
        at once, not after the worker starting, which may hang too."""
        clock = a_clock(monkeypatch)
        gate: Chan[None] = Chan(None)
        policy = SchedulerPolicy(max_workers=2, min_workers=0, ready_timeout=5.0)
        sched = HeldWorkers(rt, policy, gate)
        report: Chan[int] = Chan(None)
        hold: Chan[None] = Chan(None)
        busy = sched.spawn(aheld, report, hold)
        gate.send(None)  # worker 1 gets ready, and runs it
        report.recv(timeout=DUE)
        jobs = [sched.spawn(apid)]  # held for worker 2, which never gets ready
        until(lambda: 2 in sched._dispatcher._fleet.workers)  # Private: the live ones
        clock[0] += 5.0
        jobs.append(sched.spawn(apid))  # an event: the serving task takes a turn
        assert all(job.wait(DUE) > 0 for job in jobs)
        hold.close()
        assert busy.wait(DUE) > 0

    def test_an_isolated_task_fails_with_its_late_worker(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not with TimeoutError: what a wait that ran out raises."""
        clock = a_clock(monkeypatch)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=5.0)
        sched = HeldWorkers(rt, policy, Chan(None))
        job = sched.spawn(pid, target=Target.ISOLATED)
        until(lambda: 1 in sched._dispatcher._fleet.workers)  # Private: the live ones
        clock[0] += 5.0
        sched.spawn(pid)  # an event: the serving task takes a turn
        with pytest.raises(WorkerNotReadyError, match="worker 1 was not ready") as e:
            job.wait(DUE)
        assert not isinstance(e.value, TimeoutError)

    def test_one_in_time_is_left_alone(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = a_clock(monkeypatch)
        gate: Chan[None] = Chan(None)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=5.0)
        sched = HeldWorkers(rt, policy, gate)
        job = sched.spawn(pid)
        until(lambda: 1 in sched._dispatcher._fleet.workers)  # Private: the live ones
        clock[0] += 4.9
        gate.send(None)
        assert job.wait(DUE) > 0

    def test_one_ready_in_time_but_heard_late_is_left_alone(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its READY, queued behind another event as the deadline passes, is
        heard before a worker is judged late."""
        clock = a_clock(monkeypatch)
        gate: Chan[None] = Chan(None)
        policy = SchedulerPolicy(max_workers=2, min_workers=0, ready_timeout=5.0)
        sched = HeldWorkers(rt, policy, gate)
        jobs = [sched.spawn(pid), sched.spawn(pid)]
        dispatcher = sched._dispatcher  # Private: what its task runs
        until(lambda: len(dispatcher._fleet.workers) == 2)
        release = hold_loop(rt)
        gate.send(None)
        gate.send(None)
        # Private: the first READY went to the serving task's parked receive,
        # the second is buffered behind it
        until(lambda: len(dispatcher._events) == 1)
        clock[0] += 5.0
        release.set()
        assert all(job.wait(DUE) > 0 for job in jobs)

    def test_the_serving_task_wakes_by_the_deadline(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not only when an event comes: no event comes once the clock has
        passed the deadline, and the worker is killed all the same. Its
        deadline a millisecond off, the serving task wakes each millisecond."""
        clock = a_clock(monkeypatch)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=0.001)
        sched = HeldWorkers(rt, policy, Chan(None))  # no worker gets ready
        job = sched.spawn(pid, target=Target.ISOLATED)
        until(lambda: 1 in sched._dispatcher._fleet.workers)  # Private: the live ones
        clock[0] += 1.0  # no spawn after: only the serving task's wake finds it
        with pytest.raises(WorkerNotReadyError, match="worker 1 was not ready"):
            job.wait(DUE)

    def test_one_late_only_as_the_queued_events_are_heard_waits_a_turn(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its deadline passes while the events queued before the judging are
        handled, and its READY comes meanwhile: it is judged by the next turn,
        which hears that READY first."""
        clock = a_clock(monkeypatch)
        gates: tuple[Chan[None], ...] = (Chan(None), Chan(None))
        policy = SchedulerPolicy(max_workers=2, min_workers=0, ready_timeout=5.0)
        sched = OwnGateWorkers(rt, policy, gates)
        dispatcher = sched._dispatcher  # Private: what its task runs
        jobs = [sched.spawn(pid)]
        until(lambda: 1 in dispatcher._fleet.workers)
        clock[0] += 3.0  # worker 2 starts 3 s after worker 1
        jobs.append(sched.spawn(pid))
        until(lambda: 2 in dispatcher._fleet.workers)
        ready = dispatcher._worker_ready

        def worker_ready(wid: int) -> None:
            ready(wid)
            if wid == 1:  # in the drain: worker 2's deadline passes, its READY comes
                clock[0] += 3.0
                gates[1].send(None, timeout=0)
                until(lambda: len(dispatcher._events) == 1)

        monkeypatch.setattr(dispatcher, "_worker_ready", worker_ready)  # Private
        release = hold_loop(rt)
        jobs.append(sched.spawn(pid))  # the serving task's parked receive takes it
        gates[0].send(None, timeout=0)
        until(lambda: len(dispatcher._events) == 1)  # worker 1's READY, behind it
        clock[0] += 2.0  # past worker 1's deadline only
        release.set()
        assert all(job.wait(DUE) > 0 for job in jobs)
        workers = dispatcher._fleet.workers
        until(lambda: 2 not in workers or workers[2].ready)
        assert 2 in workers  # not killed as late

    def test_a_stopped_scheduler_kills_one_not_ready_by_then(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its drain waits for every worker to end: one hung in its start, deaf
        to the stop, is killed at its deadline rather than waited for."""
        clock = a_clock(monkeypatch)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=0.001)
        hung: Chan[None] = Chan(None)
        sched = DeafWorkers(rt, policy, hung)
        sched.spawn(pid)
        hung.recv(timeout=DUE)  # worker 1 is in its start
        sched.cancel()
        # Private: it has stopped serving; only the drain can kill it now
        until(lambda: sched._dispatcher.down)
        clock[0] += 1.0
        assert sched.join(DUE / 2)

    def test_a_drain_never_quiet_kills_one_not_ready_all_the_same(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Events from the workers still serving keep its every receive short
        of a timeout: an event handled is followed by the judging too."""
        clock = a_clock(monkeypatch)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=0.001)
        hung: Chan[None] = Chan(None)
        sched = DeafWorkers(rt, policy, hung)
        dispatcher = sched._dispatcher  # Private: what its task runs
        # Private: its receive never times out, as if events kept coming
        monkeypatch.setattr(dispatcher, "_soonest_ready", lambda: None)
        sched.spawn(pid)
        hung.recv(timeout=DUE)  # worker 1 is in its start
        sched.cancel()
        until(lambda: dispatcher.down)  # stopped serving: the drain is next
        clock[0] += 1.0
        dispatcher._events.send((dispatcher_module._WAKE,), timeout=0)  # Private
        assert sched.join(DUE / 2)

    def test_a_failed_drain_kills_one_not_ready_rather_than_join_it(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its events no longer trusted, it waits for the workers' Tasks: one
        hung in its start is not heard getting ready, and is killed."""
        clock = a_clock(monkeypatch)
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=0.001)
        hung: Chan[None] = Chan(None)
        sched = DeafWorkers(rt, policy, hung)
        dispatcher = sched._dispatcher  # Private: what its task runs

        def fails(late: list[_Worker]) -> None:
            raise RuntimeError("drain failed")

        monkeypatch.setattr(dispatcher._fleet, "kill_overdue", fails)  # Private
        sched.spawn(pid)
        hung.recv(timeout=DUE)  # worker 1 is in its start
        sched.cancel()
        until(lambda: dispatcher.down)  # stopped serving: the drain is next
        clock[0] += 1.0
        assert sched.join(DUE / 2)
        with pytest.raises(RuntimeError, match="drain failed"):
            sched.wait(DUE)

    def test_an_infinite_one_is_no_deadline(self, rt: Runtime) -> None:
        """Not a wait a thread's receive takes: a serving thread would fail."""
        policy = SchedulerPolicy(
            max_workers=1, min_workers=0, ready_timeout=float("inf")
        )
        sched = Scheduler(rt, policy, kind=TaskKind.THREAD)
        assert sched.spawn(pid).wait(DUE) > 0

    def test_one_past_a_threads_longest_wait_is_no_deadline(self, rt: Runtime) -> None:
        """Finite, but longer than threading.TIMEOUT_MAX: a thread's receive
        refuses it as it does an infinite one."""
        policy = SchedulerPolicy(max_workers=1, min_workers=0, ready_timeout=1e10)
        sched = Scheduler(rt, policy, kind=TaskKind.THREAD)
        assert sched.spawn(pid).wait(DUE) > 0


class TestClock:
    def test_one_clock_for_deadlines_and_idleness(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The load's time and a worker's idleness are on the clock the ready
        deadline is kept by: one fake clock drives retirement too."""
        clock = a_clock(monkeypatch)
        sched = scheduler(rt, max_workers=1)
        sched.spawn(pid).wait(DUE)
        until(lambda: any(w.idle_since is not None for w in sched.load().workers))
        load = sched.load()
        assert load.now == clock[0]
        assert [w.idle_since for w in load.workers] == [clock[0]]


def threads() -> int:
    """The threads of the process this runs in."""
    return threading.active_count()


async def athreads() -> int:
    return threading.active_count()


# Set in a worker by releases_loop(), for holds_loop() in the same worker
_LOOP_RELEASED = threading.Event()


async def holds_loop(report: Chan[str]) -> bool:
    """Report it runs, then block its worker's loop until releases_loop() ran
    in the same worker; False if it never did."""
    await report.asend("holding")
    return _LOOP_RELEASED.wait(DUE)  # blocks the loop on purpose


def releases_loop() -> None:
    _LOOP_RELEASED.set()


def logs_a_warning() -> None:
    this_task().lg.warning("a record for the scheduling process")


class TestThreads:
    def test_the_scheduling_process_holds_io_the_loop_and_then_the_log_thread(
        self,
    ) -> None:
        """A runtime with a scheduler adds rt-io, the loop and the log thread,
        which reads its workers' log sockets, to its process, whatever its
        workers run or log; and a thread for each thread task spawned on it."""
        before = set(threading.enumerate())

        def added() -> list[str]:
            """The runtime's threads started since: a test run has its own."""
            new = set(threading.enumerate()) - before
            return sorted(t.name for t in new if t.name.startswith("appinfra-rt"))

        lg = LoggerFactory.create_root(LogConfig.from_params(level="warning"))
        with Runtime(lg, local_config()) as rt:
            sched = scheduler(rt, max_workers=1)
            sched.spawn(pid).wait(DUE)
            with_log = ["appinfra-rt-io", "appinfra-rt-log", "appinfra-rt-loop"]
            assert added() == with_log
            sched.spawn(logs_a_warning).wait(DUE)
            assert added() == with_log
            release = threading.Event()
            task = rt.spawn(release.wait, DUE)
            assert len(added()) == len(with_log) + 1
            release.set()
            task.wait(DUE)

    def test_a_sync_slot_holds_no_thread(self, rt: Runtime) -> None:
        """A worker's threads do not grow with its sync slots: only a sync
        job that runs holds one."""
        one = scheduler(rt, max_workers=1, sync_slots=1)
        eight = scheduler(rt, max_workers=1, sync_slots=8)
        assert eight.spawn(threads).wait(DUE) == one.spawn(threads).wait(DUE)

    def test_a_worker_holds_four_threads_and_one_per_sync_job(
        self, rt: Runtime
    ) -> None:
        """Main, rt-io, the loop and control, with no sync job running: an
        async job counts them from the loop. Each running sync job adds its
        own, the one counting too."""
        sched = scheduler(rt, max_workers=1, sync_slots=4)
        assert sched.spawn(athreads).wait(DUE) == 4
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        tasks = [sched.spawn(held, report, gate) for _ in range(3)]
        drain(report, 3)
        busy = sched.spawn(threads).wait(DUE)
        gate.close()
        for t in tasks:
            t.wait(DUE)
        assert busy == 4 + 4

    def test_a_sync_job_runs_while_the_workers_loop_is_held(self, rt: Runtime) -> None:
        """An async job blocking its worker's loop holds back no sync job
        there: one starts, runs and reports meanwhile."""
        sched = scheduler(rt, max_workers=1)
        report: Chan[str] = Chan(None)
        holding = sched.spawn(holds_loop, report)
        assert report.recv(timeout=DUE) == "holding"
        sched.spawn(releases_loop).wait(DUE)
        assert holding.wait(DUE) is True


async def loop_tasks() -> int:
    """The coroutines on the loop this runs on, itself included."""
    return len(asyncio.all_tasks())


class TestHandle:
    """A task spawned on a scheduler is a handle in the scheduling process."""

    def test_a_task_in_flight_adds_no_coroutine_to_the_loop(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        sched.spawn(pid).wait(DUE)  # its worker is up
        idle = rt.spawn(loop_tasks).wait(DUE)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        tasks = [sched.spawn(aheld, report, gate) for _ in range(5)]
        drain(report, 5)
        assert rt.spawn(loop_tasks).wait(DUE) == idle
        gate.close()
        for t in tasks:
            t.wait(DUE)


class TestEnds:
    def test_a_job_error_comes_back_with_the_worker_traceback(
        self, rt: Runtime
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(ValueError, match="boom") as info:
            sched.spawn(fails).wait(DUE)
        assert any("in the worker" in note for note in info.value.__notes__)

    def test_a_job_sends_its_end_on_done(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        done: Chan[TaskDone] = Chan(1)
        t = sched.spawn(identity, 7, name="seven", done=done)
        end = done.recv(timeout=DUE)
        assert (end.task_id, end.name, end.result, end.error) == (
            t.id,
            "seven",
            7,
            None,
        )

    def test_a_job_raising_cancelled_error_fails_with_it(self, rt: Runtime) -> None:
        """Its own CancelledError is its outcome, not its runner's cancel:
        the runner reports it and takes the next job, in its one slot."""
        sched = scheduler(rt, max_workers=1, async_slots=1)
        with pytest.raises(asyncio.CancelledError):
            sched.spawn(cancels_itself).wait(DUE)
        assert sched.spawn(apid).wait(DUE) != os.getpid()

    def test_a_dead_worker_fails_its_job_and_another_starts(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(ProcessExitError):
            sched.spawn(dies).wait(DUE)
        assert sched.spawn(pid).wait(DUE) > 0

    @pytest.mark.parametrize(
        "error", [ValueError, StoppedError], ids=["error", "stopped-error"]
    )
    @pytest.mark.parametrize("fn", [identity, aidentity], ids=["sync", "async"])
    def test_a_call_its_worker_cannot_restore_fails_it_alone(
        self, rt: Runtime, fn: Callable[..., Any], error: type[Exception]
    ) -> None:
        """Restored as the job starts, not in the worker's receive: the
        error is the job's outcome, and the worker serves on. A StoppedError
        is a failure as any: the job was not stopped."""
        sched = scheduler(rt, max_workers=1)
        before = sched.spawn(pid).wait(DUE)
        with pytest.raises(error, match="restored in another process"):
            sched.spawn(fn, RestoresWhereMade(error)).wait(DUE)
        assert sched.spawn(pid).wait(DUE) == before

    def test_workers_that_never_get_ready_stop_the_scheduler(self, rt: Runtime) -> None:
        """A worker dead before it is ready has no job to fail: the jobs
        waiting for one fail once several in a row have, and no more start."""
        sched = NoWorkerStarts(rt, SchedulerPolicy(max_workers=1))
        with pytest.raises(ProcessExitError):
            sched.spawn(pid).wait(DUE)
        assert sched.started == 3
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)
        with pytest.raises(ProcessExitError):  # its own outcome, as its jobs'
            sched.wait(DUE)

    def test_an_error_serving_fails_the_jobs_with_it(self, rt: Runtime) -> None:
        """A policy's error on the serving task stops the scheduler, the jobs
        failing with it, not with a stop that hides it."""
        sched = Scheduler(rt, FailingRetire(max_workers=1))
        with pytest.raises(ValueError, match="retire failed"):
            sched.spawn(pid).wait(DUE)
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)
        with pytest.raises(ValueError, match="retire failed"):  # its own outcome
            sched.wait(DUE)

    def test_an_error_dispatching_from_spawn_stops_the_scheduler(
        self, rt: Runtime
    ) -> None:
        """A policy's error while spawn() dispatches fails that job, and
        stops the scheduler as on the serving task: the job is not left
        queued, to run once the policy places it after all."""

        class PlaceFailsOnce(SchedulerPolicy):
            failed: ClassVar[list[bool]] = []

            def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
                if not self.failed:
                    self.failed.append(True)
                    raise ValueError("place failed")
                return super().place(lane, load)

        sched = Scheduler(rt, PlaceFailsOnce(max_workers=1))
        with pytest.raises(ValueError, match="place failed"):
            sched.spawn(pid).wait(DUE)
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)

    def test_a_timeout_serving_is_an_error_not_a_quiet_wait(self, rt: Runtime) -> None:
        """Only the wait for an event times out quietly: a TimeoutError from
        a policy fails the jobs as any error does."""
        sched = Scheduler(rt, TimingOutPlace(max_workers=1))
        with pytest.raises(TimeoutError, match="place failed"):
            sched.spawn(pid).wait(DUE)


class FailingRetire(SchedulerPolicy):
    """A policy with a bug: retire() raises, on the serving task. It places
    no job: one a worker has ends there, as its function does, while one
    still waiting fails with the scheduler's error."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        return None

    def retire(self, load: SchedulerLoad) -> list[int]:
        raise ValueError("retire failed")


class TimingOutPlace(SchedulerPolicy):
    """A policy whose place() times out once a worker is ready to take a job."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        if any(w.ready for w in load.workers):
            raise TimeoutError("place failed")
        return None


def exit_now(*args: Any) -> None:
    """A worker's call that exits before it is ready."""
    os._exit(3)


class CountsStarts(Dispatcher):
    """Counts the workers it starts."""

    started = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        start = self._fleet.start  # Private

        def counted(dedicated_job: _Job | None = None) -> None:
            self.started += 1
            start(dedicated_job)

        self._fleet.start = counted  # type: ignore[method-assign]


class NoWorkerStarts(Scheduler):
    """A scheduler whose every worker exits before it is ready."""

    _worker = staticmethod(exit_now)
    _dispatches = CountsStarts  # Private: what its task runs

    @property
    def started(self) -> int:
        """The workers started so far."""
        return cast(CountsStarts, self._dispatcher).started


class TestCancel:
    def test_a_queued_job_cancelled_never_runs(self, rt: Runtime) -> None:
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        first = sched.spawn(held, report, gate)
        drain(report, 1)
        queued = sched.spawn(held, report, gate)
        until(lambda: sched.load().queued[SchedulerLane.SYNC] == 1)
        queued.cancel()
        with pytest.raises(StoppedError):
            queued.wait(DUE)
        gate.close()
        first.wait(DUE)
        assert len(report) == 0  # the cancelled job never reported

    def test_a_task_cancelled_before_its_submit_is_read_is_never_sent(
        self, rt: Runtime
    ) -> None:
        """The cancel sets the Task's stop before its STOP follows the SUBMIT:
        the serving task sees it as it takes the job, and sends it nowhere."""
        sent: list[int] = []

        class Recording(Dispatcher):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                send = self._board._send  # Private

                def recorded(job: _Job, w: _Worker) -> None:
                    sent.append(job.id)
                    send(job, w)

                self._board._send = recorded  # type: ignore[method-assign]

        sched = dispatched_by(Recording)(rt, SchedulerPolicy(max_workers=1))
        sched.spawn(pid).wait(DUE)  # its worker is up and idle
        sent.clear()
        release = hold_loop(rt)  # the serving task reads nothing meanwhile
        try:
            task = sched.spawn(pid)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(StoppedError):
            task.wait(DUE)
        assert sent == []

    def test_a_running_job_cancelled_is_stopped_in_its_worker(
        self, rt: Runtime
    ) -> None:
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        running = sched.spawn(until_stopped, report)
        drain(report, 1)
        running.cancel()
        # It saw its stop and returned: its result, as any task's
        assert running.wait(DUE) is True
        assert sched.spawn(pid).wait(DUE) > 0  # its slot was freed

    def test_a_queued_job_killed_never_runs(self, rt: Runtime) -> None:
        """No worker has it: it ends at once, as a cancelled one does."""
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        first = sched.spawn(held, report, gate)
        drain(report, 1)
        queued = sched.spawn(held, report, gate)
        until(lambda: sched.load().queued[SchedulerLane.SYNC] == 1)
        queued.kill()
        with pytest.raises(StoppedError):
            queued.wait(DUE)
        gate.close()
        first.wait(DUE)
        assert len(report) == 0  # the killed job never reported

    def test_a_sync_job_killed_on_a_shared_worker_is_only_told(
        self, rt: Runtime
    ) -> None:
        """A plain function runs on a thread in its worker: its stop is
        set, and the worker, shared, is not killed for it."""
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        running = sched.spawn(until_stopped, report)
        worker = drain(report, 1)[0]
        running.kill()
        assert running.wait(DUE) is True  # it saw its stop and returned
        assert sched.spawn(pid).wait(DUE) == worker  # the same worker lives on

    def test_a_cancel_reaches_a_job_on_a_retiring_worker(self, rt: Runtime) -> None:
        """A worker retired while it runs a job goes on running it: a cancel
        of that job still reaches its function."""
        retire = threading.Event()

        class RetiresOnDemand(SchedulerPolicy):
            """Retires every worker, busy or not, once told to."""

            def retire(self, load: SchedulerLoad) -> list[int]:
                return [w.id for w in load.workers] if retire.is_set() else []

            def next_check(self, load: SchedulerLoad) -> float | None:
                return 0.01

        sched = Scheduler(rt, RetiresOnDemand(max_workers=1))
        report: Chan[int] = Chan(None)
        task = sched.spawn(until_stopped, report)
        drain(report, 1)
        (worker,) = sched._dispatcher._fleet.workers.values()  # Private
        retire.set()
        until(lambda: worker.retiring)
        task.cancel()
        # until_stopped() returns whether its stop was set: True only if the
        # cancel reached it, False once its own wait has run out
        assert task.wait(DUE * 2) is True

    def test_a_cancelled_task_whose_worker_dies_ends_with_the_worker(
        self, rt: Runtime
    ) -> None:
        """The Task waits for its function's end: here only the worker's death
        tells of it, and is the outcome. The scheduler goes on, on a new
        worker."""
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        task = sched.spawn(dies_once_stopped, report)
        (dead,) = drain(report, 1)
        task.cancel()
        with pytest.raises(ProcessExitError):
            task.wait(DUE)
        assert sched.spawn(pid).wait(DUE) not in (dead, os.getpid())

    def test_a_function_ending_as_its_task_is_cancelled_ends_the_task(
        self, rt: Runtime
    ) -> None:
        """The function's end reaches the serving task, then the cancel: the
        events are handled in the order sent, so the Task ends with what the
        function returned, and the cancel finds no job left to stop."""
        still_running: list[bool] = []

        class Recording(Dispatcher):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                board = self._board  # Private
                stop = board.stop

                def recorded(jid: int, level: int, policy: Any) -> None:
                    still_running.append(jid in board.jobs)
                    stop(jid, level, policy)

                board.stop = recorded  # type: ignore[method-assign]

        sched = dispatched_by(Recording)(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        task = sched.spawn(held, report, gate)
        (worker,) = drain(report, 1)
        release = hold_loop(rt)  # what is scheduled from here runs after, in order
        try:
            gate.close()  # the function returns in its worker
            # Private: its end was handed to the serving task, which the held
            # loop keeps from handling it
            until(lambda: not sched._events._state.receivers)
            task.cancel()  # its event comes after the end
        finally:
            release.set()
        assert task.wait(DUE) == worker  # held() returns its worker's pid
        until(lambda: still_running == [False])  # the end was handled first


def stopped_then_works(*args: Any) -> None:
    """A worker stopped before it starts its tasks: none of them is called."""
    this_task().stop.set()
    work(*args)


class StoppedWorkers(Scheduler):
    """Every worker is stopped as it starts, before its control thread runs."""

    _worker = staticmethod(stopped_then_works)  # Private: the call each worker runs


class TestStop:
    def test_a_task_submitted_as_the_scheduler_stops_ends_as_stopped(
        self, rt: Runtime
    ) -> None:
        """Submitted, and never taken: the serving task is stopped before it
        reads the event, with no worker whose end it would wait for."""
        sched = scheduler(rt, min_workers=0, max_workers=1)
        release = hold_loop(rt)  # the serving task takes nothing meanwhile
        try:
            task = sched.spawn(pid)
            sched.cancel()
        finally:
            release.set()
        with pytest.raises(StoppedError, match="the scheduler is stopped"):
            task.wait(DUE)

    def test_the_serving_task_lost_ends_no_task_from_the_losing_thread(
        self, rt: Runtime
    ) -> None:
        """Lost, its drain may still run on the loop: the end reported for it
        leaves the jobs to the drain, or to their own Tasks' loss."""
        sched = scheduler(rt, max_workers=1)
        release = hold_loop(rt)  # the serving task takes nothing meanwhile
        try:
            task = sched.spawn(pid)
            lost = TaskDone(sched.id, None, None, TaskLostError(sched.id))
            sched._dispatcher.ended(lost)  # Private: what _on_end() calls with it
            assert task.alive()
        finally:
            release.set()
        assert task.wait(DUE) != os.getpid()  # ran in its worker after all

    def test_a_worker_stopped_before_its_control_thread_runs_ends(
        self, rt: Runtime
    ) -> None:
        """Its control task is never called, so the control loop never ends
        the sync jobs: the worker ends all the same, at once."""
        sched = StoppedWorkers(rt, SchedulerPolicy(max_workers=1, min_workers=1))
        # Read once: the worker ends at once, and leaves _workers as it does
        found: list[Any] = []

        def started() -> bool:
            found[:] = list(sched._dispatcher._fleet.workers.values())[:1]  # Private
            return bool(found)

        until(started)
        (first,) = found
        assert first.task.join(DUE)

    def test_a_worker_wanted_as_the_runtime_shuts_down_is_a_stop(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The runtime's cancel has closed it to new tasks and stopped no task
        yet: a queued job's worker cannot start. That is the stop, not a
        failure of the scheduler: the job ends as stopped, and nothing is logged."""
        sched = one_at_a_time(rt)
        warned: list[str] = []
        monkeypatch.setattr(
            sched._dispatcher._lg, "warning", lambda m, **_: warned.append(m)
        )
        report: Chan[int] = Chan(None)
        first = sched.spawn(dies_once_stopped, report)
        drain(report, 1)
        queued = sched.spawn(pid)
        until(lambda: sched.load().queued[SchedulerLane.SYNC] == 1)
        monkeypatch.setattr(rt, "_closing", True)  # Private: the rt's cancel begun
        try:
            first.cancel()  # its worker dies with it: the queued job needs another
            with pytest.raises(ProcessExitError):
                first.wait(DUE)
            with pytest.raises(StoppedError):
                queued.wait(DUE)
            assert "scheduler failed" not in warned
        finally:
            monkeypatch.undo()

    def test_a_job_submitted_as_the_runtime_shuts_down_ends_stopped(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its worker is refused as the job is submitted: the same stop."""
        # No min worker: one started before the patch below would run the job
        sched = scheduler(rt, max_workers=1, min_workers=0)
        warned: list[str] = []
        monkeypatch.setattr(
            sched._dispatcher._lg, "warning", lambda m, **_: warned.append(m)
        )

        spawn_for = rt._spawn_for  # Private: what the scheduler spawns through

        def refuses_workers(
            spawner: Any,
            fn: Any,
            args: Any,
            name: Any,
            done: Any,
            target: Any,
            *rest: Any,
        ) -> Any:
            if target is Target.ISOLATED:  # a worker: refused as by a shutdown
                raise NotRunningError("runtime is not running")
            return spawn_for(spawner, fn, args, name, done, target, *rest)

        monkeypatch.setattr(rt, "_spawn_for", refuses_workers)
        with pytest.raises(StoppedError):  # its own worker: started by _submit() alone
            sched.spawn(pid, target=Target.ISOLATED).wait(DUE)
        assert "scheduler failed" not in warned

    def test_a_policys_refusal_is_its_failure_not_a_stop(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """NotRunningError from a policy is not the runtime shutting down: the
        jobs fail with it, and the scheduler's failure is logged."""

        class PlacesElsewhere(SchedulerPolicy):
            def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
                raise NotRunningError("another runtime")

        sched = Scheduler(rt, PlacesElsewhere(max_workers=1))
        warned: list[str] = []
        monkeypatch.setattr(
            sched._dispatcher._lg, "warning", lambda m, **_: warned.append(m)
        )
        with pytest.raises(NotRunningError, match="another runtime"):
            sched.spawn(pid).wait(DUE)
        assert "scheduler failed" in warned

    def test_stop_fails_only_the_jobs_no_worker_has(self, rt: Runtime) -> None:
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        running = sched.spawn(until_stopped, report)
        drain(report, 1)
        queued = sched.spawn(pid)
        sched.cancel()
        assert running.wait(DUE) is True  # it ran: see the tests below
        with pytest.raises(StoppedError):  # no worker had it: it never ran
            queued.wait(DUE)
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)

    @pytest.mark.parametrize("cancelled", [False, True], ids=["running", "cancelled"])
    def test_stop_ends_a_task_once_its_function_has(
        self, rt: Runtime, cancelled: bool
    ) -> None:
        """The function's last act, reported on the Chan its Task's end goes
        to, comes before that end: the Task does not end while its function
        still runs. Also for a Task cancelled as the stop lands."""
        sched = one_at_a_time(rt)
        report: Chan[Any] = Chan(None)
        task = sched.spawn(reports_its_stop, report, done=report)
        assert report.recv(timeout=DUE) == "running"
        if cancelled:
            release = hold_loop(rt)  # the cancel and the stop run in one pass
            try:
                task.cancel()
                sched.cancel()
            finally:
                release.set()
        else:
            sched.cancel()
        assert report.recv(timeout=DUE) == "stopping"
        assert isinstance(report.recv(timeout=DUE), TaskDone)

    # A stopped scheduler's running job ends its Task with what its function
    # did once it was told to stop: the cases below

    @pytest.mark.parametrize(
        "target", [Target.SCHED, Target.ISOLATED], ids=["shared", "dedicated"]
    )
    def test_stop_gives_the_result_of_a_function_that_returns(
        self, rt: Runtime, target: Target
    ) -> None:
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        task = sched.spawn(until_stopped, report, target=target)
        drain(report, 1)
        sched.cancel()
        assert task.wait(DUE) is True  # until_stopped() returns its stop's wait

    def test_stop_gives_the_result_of_an_async_function_that_returns(
        self, rt: Runtime
    ) -> None:
        """A function on the loop is told to stop by its cancel."""
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        task = sched.spawn(areturns_once_stopped, report)
        drain(report, 1)
        sched.cancel()
        assert task.wait(DUE) == "finished"

    def test_the_runtimes_stop_ends_a_task_once_its_function_has(
        self, rt: Runtime
    ) -> None:
        """As a stop through its owner: the function's last act comes before
        its Task's end."""
        sched = scheduler(rt, max_workers=1)
        report: Chan[Any] = Chan(None)
        sched.spawn(reports_its_stop, report, done=report)
        assert report.recv(timeout=DUE) == "running"
        rt.cancel(DUE).join()
        assert report.recv(timeout=DUE) == "stopping"
        assert isinstance(report.recv(timeout=DUE), TaskDone)

    def test_a_failure_ends_a_running_job_as_its_function_does(
        self, rt: Runtime
    ) -> None:
        """The scheduler failing, its workers are stopped as by a stop: a job
        whose function returns in time gives its result; one its stop ended
        fails with the scheduler's error, not with a stop that hides it."""
        failing = threading.Event()

        class PlaceFails(SchedulerPolicy):
            def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
                if failing.is_set():
                    raise ValueError("place failed")
                return super().place(lane, load)

        sched = Scheduler(rt, PlaceFails(max_workers=2, sync_slots=2))
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        returning = sched.spawn(until_stopped, report)
        stopped = sched.spawn(held, report, gate)  # its stop ends its wait
        drain(report, 2)
        failing.set()
        with pytest.raises(ValueError, match="place failed"):
            sched.spawn(pid).wait(DUE)
        assert returning.wait(DUE) is True
        with pytest.raises(ValueError, match="place failed"):
            stopped.wait(DUE)

    def test_stop_an_error_raised_while_stopping_is_the_outcome(
        self, rt: Runtime
    ) -> None:
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        task = sched.spawn(fails_once_stopped, report)
        drain(report, 1)
        sched.cancel()
        with pytest.raises(ValueError, match="failed while stopping"):
            task.wait(DUE)

    def test_stop_ends_the_task_of_a_function_ignoring_it_with_its_worker(
        self,
    ) -> None:
        """The runtime's shutdown ends its worker by force, past its
        stop_timeout: the Task ends then, not before, as stopped."""
        config = local_config(stop_timeout=0.2)
        lg = LoggerFactory.create_root(LogConfig.from_params(level="warning"))
        with Runtime(lg, config) as quick:
            sched = scheduler(quick, max_workers=1)
            report: Chan[int] = Chan(None)
            task = sched.spawn(spins, report)
            drain(report, 1)
            (worker,) = sched._dispatcher._fleet.workers.values()
            quick.cancel().join()
            with pytest.raises(StoppedError):
                task.wait(DUE)
            assert not worker.task.alive()  # its function went with its worker

    def test_a_stopped_schedulers_load_drops_each_worker_as_it_ends(self) -> None:
        """load() follows a stopped scheduler's workers as each ends, not
        only once the last has: one whose function ignores its stop may run
        long after the others."""
        config = local_config(stop_timeout=0.2)
        lg = LoggerFactory.create_root(LogConfig.from_params(level="warning"))
        with Runtime(lg, config) as quick:
            sched = one_at_a_time(quick)
            report: Chan[int] = Chan(None)
            returning = sched.spawn(until_stopped, report)
            sched.spawn(spins, report, target=Target.ISOLATED)  # on a worker of its own
            drain(report, 2)
            assert len(sched.load().workers) == 2
            sched.cancel(math.inf)  # no kill: the one that spins stays until the exit
            assert returning.wait(DUE) is True
            until(lambda: len(sched.load().workers) == 1)

    def test_a_drain_cancelled_before_it_runs_is_started_again(
        self, rt: Runtime
    ) -> None:
        """The loop's stop cancels every task on it, and one cancelled before
        its first step never runs: the drain that keeps a stopped scheduler's
        Tasks waiting for their jobs can end that way. The serving task starts
        another, or those Tasks would wait for good."""
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        task = sched.spawn(until_stopped, report)
        drain(report, 1)
        loop = rt._host.loop  # Private: the loop the scheduler's tasks run on
        cancelled = threading.Event()

        def cancel_unstarted_drain() -> None:
            """On the loop, once per pass until done: it is queued ahead of
            the first step of any task made in the pass before."""
            for each in asyncio.all_tasks(loop):
                coro = each.get_coro()
                if (
                    getattr(coro, "__qualname__", "") == Dispatcher._drain.__qualname__
                    and inspect.getcoroutinestate(coro) == inspect.CORO_CREATED
                ):
                    each.cancel()
                    cancelled.set()
                    return
            if not sched._dispatcher._drained:
                loop.call_soon(cancel_unstarted_drain)

        loop.call_soon_threadsafe(cancel_unstarted_drain)
        sched.cancel()
        assert task.wait(DUE) is True  # its Task ended, with its function's result
        assert cancelled.is_set()  # and a drain was cancelled before it ran

    def test_an_error_draining_leaves_no_task_waiting(
        self, rt: Runtime, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failure while a stopped scheduler waits for its workers ends the
        jobs left, with that failure: none waits on an end nobody will
        report. It is logged: nothing waits for the serving task, to see it
        there."""

        gate: Chan[None] = Chan(0)

        class FailsDraining(Dispatcher):
            def _shut_down(self, error: BaseException) -> None:  # Private
                super()._shut_down(error)
                gate.close()  # the job's end comes after it, while draining

            def _on(self, event: Any) -> None:  # Private: each worker event
                if self.down:
                    raise ValueError("drain failed")
                super()._on(event)

        sched = dispatched_by(FailsDraining)(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        task = sched.spawn(held_deaf_to_its_stop, report, gate)
        drain(report, 1)
        rt.cancel(DUE).join()
        with pytest.raises(ValueError, match="drain failed"):
            task.wait(DUE)
        assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
            "scheduler drain failed"
        ]

    def test_an_error_draining_is_its_outcome_once_its_workers_end(
        self, rt: Runtime
    ) -> None:
        """Its wait() raises the drain's error, and only once every worker
        has ended: none is left running behind an end that looks clean."""

        gate: Chan[None] = Chan(0)

        class FailsDraining(Dispatcher):
            def _shut_down(self, error: BaseException) -> None:  # Private
                super()._shut_down(error)
                gate.close()  # the job's end comes after it, while draining

            def _on(self, event: Any) -> None:  # Private: each worker event
                if self.down:
                    raise ValueError("drain failed")
                super()._on(event)

        sched = dispatched_by(FailsDraining)(rt, SchedulerPolicy(max_workers=1))
        report: Chan[int] = Chan(None)
        task = sched.spawn(held_deaf_to_its_stop, report, gate)
        drain(report, 1)
        (worker,) = sched._dispatcher._fleet.workers.values()  # Private
        with pytest.raises(ValueError, match="drain failed"):
            sched.cancel().wait(DUE)
        assert not worker.task.alive()
        with pytest.raises(ValueError, match="drain failed"):  # its jobs' too
            task.wait(DUE)

    def test_a_submit_buffered_behind_a_policy_error_ends_with_it(
        self, rt: Runtime
    ) -> None:
        """A job read while draining ends with the error the scheduler shut
        down with, as those no worker had: not with a stop."""
        armed = threading.Event()

        class FailsPlacingOnceArmed(SchedulerPolicy):
            def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
                if armed.is_set():
                    raise ValueError("place failed")
                return super().place(lane, load)

        sched = Scheduler(rt, FailsPlacingOnceArmed(max_workers=1))
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            sched.spawn(held_deaf_to_its_stop, report, gate)  # keeps it draining
            drain(report, 1)
            release = hold_loop(rt)  # both submits wait, the second behind the first
            try:
                armed.set()
                first, second = sched.spawn(pid), sched.spawn(pid)
            finally:
                release.set()
            with pytest.raises(ValueError, match="place failed"):
                first.wait(DUE)
            with pytest.raises(ValueError, match="place failed"):
                second.wait(DUE)
        finally:
            gate.close()

    def test_its_kill_kills_the_worker_of_a_job_that_ignores_its_stop(
        self, rt: Runtime
    ) -> None:
        """Its hard stop is its workers': it ends, not lost, and the job's
        Task with it."""
        sched = one_at_a_time(rt)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            task = sched.spawn(held_deaf_to_its_stop, report, gate)
            drain(report, 1)
            assert sched.kill().join(DUE)
            assert not sched.lost
            with pytest.raises(StoppedError):
                task.wait(DUE)
        finally:
            gate.close()

    def test_a_scope_that_kills_what_outlives_it_kills_its_workers(
        self, rt: Runtime
    ) -> None:
        """Spawned in a Scope, its kill is the scope's too: a job that ignores
        its stop leaves no worker behind once the scope is left."""
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        try:
            with Scope(rt) as scope:
                sched = Scheduler(rt, SchedulerPolicy(max_workers=1), scope=scope)
                task = sched.spawn(held_deaf_to_its_stop, report, gate)
                drain(report, 1)
                scope.cancel(0)  # kills what still runs: leaving waits for it
            assert sched.join(DUE)
            assert not sched.lost
            with pytest.raises(StoppedError):
                task.wait(DUE)
        finally:
            gate.close()

    def test_its_cancel_is_no_failure(
        self, rt: Runtime, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Stopped through its stop alone, as the runtime's stop stops it
        first: quietly, not logged as a failure."""
        sched = scheduler(rt, max_workers=1, min_workers=1)
        until(lambda: len(sched.load().workers) == 1)  # it serves: its loop task runs
        sched.cancel()
        until(lambda: sched._dispatcher.down)
        assert [
            r.getMessage() for r in caplog.records if r.levelname == "WARNING"
        ] == []

    def test_its_wait_returns_once_it_has_stopped(self, rt: Runtime) -> None:
        """Its task learns of its stop from its wait for an event, and
        returns: no cancel ends it at an await of its shutdown."""
        sched = scheduler(rt, max_workers=1, min_workers=1)
        until(lambda: len(sched.load().workers) == 1)  # it serves: its loop task runs
        assert sched.cancel().wait(DUE) is None
        assert sched.load().workers == ()  # every worker has ended

    def test_stopped_before_it_serves_it_refuses_jobs(self, rt: Runtime) -> None:
        """Stopped before its loop task ever runs, which then never
        does: no job is taken, to wait for a scheduler that is not there."""
        release = hold_loop(rt)
        try:
            sched = one_at_a_time(rt)
            sched.cancel()
        finally:
            release.set()
        until(lambda: not sched.alive())
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)

    def test_the_stop_of_the_task_that_made_it_does_not_stop_it(
        self, rt: Runtime
    ) -> None:
        """It is a task of its runtime, a peer of the one that made it."""
        made: Chan[Scheduler] = Chan(1)
        maker = rt.spawn(makes_a_scheduler, rt, made)
        sched = made.recv(timeout=DUE)
        assert maker.cancel().join(DUE)
        assert sched.spawn(pid).wait(DUE) != os.getpid()

    def test_spawned_on_a_scope_it_stops_with_the_scope(self, rt: Runtime) -> None:
        """The scope holds it as any of its tasks, and waits for its end."""
        scope = Scope(rt)
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), scope=scope)
        assert scope.tasks == (sched,)  # the handle the scope holds is equal
        assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert scope.cancel().join(DUE)
        assert not sched.alive()
        with pytest.raises(NotRunningError, match="stopped"):
            sched.spawn(pid)

    @pytest.mark.parametrize("kind", OWN_KINDS)
    def test_a_scope_of_another_runtime_is_refused(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        """Its task runs where its workers do: in a scope of another runtime
        it would outlive the shutdown of its own."""
        other = Runtime(rt.lg, local_config())
        other.start()
        policy = SchedulerPolicy(min_workers=0)
        try:
            with pytest.raises(RuntimeError, match="belongs to another runtime"):
                Scheduler(rt, policy, scope=Scope(other), kind=kind)
            assert not rt._tasks and not other._tasks  # nothing was started
        finally:
            other.cancel(DUE).join()

    @pytest.mark.parametrize("kind", OWN_KINDS)
    def test_no_other_thing_is_taken_for_its_scope(
        self, rt: Runtime, kind: TaskKind
    ) -> None:
        no_scope: Any = rt
        with pytest.raises(TypeError, match="scope must be a Scope"):
            Scheduler(rt, SchedulerPolicy(min_workers=0), scope=no_scope, kind=kind)
        assert not rt._tasks

    def test_a_scope_nested_in_one_of_its_runtime_takes_it(self, rt: Runtime) -> None:
        with Scope(rt) as outer:
            sched = Scheduler(rt, SchedulerPolicy(max_workers=1), scope=Scope(outer))
            assert sched.spawn(pid).wait(DUE) != os.getpid()
        assert not sched.alive()

    def test_it_is_a_task_as_any(self, rt: Runtime) -> None:
        sched = Scheduler(rt, SchedulerPolicy(max_workers=1), name="render")
        assert isinstance(sched, Task)
        assert (sched.name, sched.kind, sched.process) == (
            "render",
            TaskKind.LOOP,
            None,
        )
        assert len({sched, sched}) == 1 and sched != sched.spawn(pid)

    @pytest.mark.parametrize("target", [Target.SCHED, Target.ISOLATED])
    def test_no_job_is_handed_out_once_stopped(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch, target: Target
    ) -> None:
        """Not by an event that came before the stop either: here the job's
        worker getting ready, while the serving task waits."""
        gate: Chan[None] = Chan(None)
        policy = SchedulerPolicy(min_workers=0, max_workers=1)
        sched = HeldWorkers(rt, policy, gate)
        sent: list[int] = []
        dispatcher = sched._dispatcher  # Private: what its task runs
        board = dispatcher._board
        monkeypatch.setattr(board, "_send", lambda job, _: sent.append(job.id))
        job = sched.spawn(pid, target=target)
        events = sched._events  # Private: its receiver is the serving task
        until(
            lambda: (
                bool(sched._dispatcher._fleet.workers) and bool(events._state.receivers)
            )
        )
        release = hold_loop(rt)
        try:
            gate.send(None)
            until(lambda: not events._state.receivers)  # the worker's event has come
            sched.cancel()
        finally:
            release.set()
        with pytest.raises(StoppedError):
            job.wait(DUE)
        assert sent == []


class TestRefused:
    def test_a_function_that_does_not_pickle(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="pickled"):
            sched.spawn(lambda: 1)

    def test_arguments_that_do_not_pickle(self, rt: Runtime) -> None:
        """Refused at spawn(), as a function that does not pickle is."""
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="pickled"):
            sched.spawn(identity, threading.Lock())
        assert sched.spawn(identity, 1).wait(DUE) == 1

    def test_a_pickle_that_times_out(self, rt: Runtime) -> None:
        """Its TimeoutError is a call that does not pickle, not a full lane."""
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="pickled"):
            sched.spawn(identity, _TimesOut(False))

    def test_a_call_past_a_frame(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Too long to go to a worker in one frame: a gigabyte, cut short here."""
        monkeypatch.setattr(scheduler_module, "MAX_CALL", 1_000)
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TypeError, match="exceed a frame"):
            sched.spawn(identity, b"x" * 2_000)
        assert sched.spawn(identity, 1).wait(DUE) == 1

    def test_a_sync_job_its_busy_worker_cannot_restore_fails_it_alone(
        self, rt: Runtime
    ) -> None:
        """Restored as it starts in the worker: it fails as its own call
        would, and the job beside it runs on."""
        sched = scheduler(rt, max_workers=1, sync_slots=2)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        holding = sched.spawn(held, report, gate)
        drain(report, 1)
        try:
            bad = sched.spawn(identity, OnlyHere(os.getpid()))
            with pytest.raises(RuntimeError, match="restored outside its"):
                bad.wait(DUE)
        finally:
            gate.close()
        assert holding.wait(DUE) > 0

    def test_arguments_that_do_not_unpickle_fail_the_job(self, rt: Runtime) -> None:
        """They pickle, so only restoring them, in the worker, fails: that
        fails the job, and the worker serves on."""
        sched = scheduler(rt, max_workers=1)
        before = sched.spawn(pid).wait(DUE)
        with pytest.raises(ValueError):
            sched.spawn(identity, _RestoresWithAnError()).wait(DUE)
        assert sched.spawn(pid).wait(DUE) == before

    def test_a_restore_that_times_out_fails_only_its_job(self, rt: Runtime) -> None:
        sched = scheduler(rt, max_workers=1)
        with pytest.raises(TimeoutError):
            sched.spawn(identity, _TimesOut(True)).wait(DUE)
        assert sched.spawn(identity, 1).wait(DUE) == 1

    def test_a_call_changed_after_spawn_is_not_what_runs(self, rt: Runtime) -> None:
        """Pickled at spawn(): a caller changing the arguments, or the state
        a callable carries, while the job is queued changes nothing it gets."""
        sched = scheduler(rt, max_workers=1)
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        holding = sched.spawn(held, report, gate)  # the one slot: the rest queue
        drain(report, 1)
        args, carried = [1, 2], [1, 2]
        by_args = sched.spawn(identity, args)
        by_fn = sched.spawn(functools.partial(identity, carried))
        args.append(3)
        carried.append(3)
        gate.close()
        assert (by_args.wait(DUE), by_fn.wait(DUE)) == ([1, 2], [1, 2])
        holding.wait(DUE)

    def test_a_call_is_pickled_once(
        self, rt: Runtime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At spawn(): not again to copy it, nor to send it to its worker."""
        monkeypatch.setattr(CountsPickles, "pickled", 0)
        sched = scheduler(rt, max_workers=1)
        sched.spawn(identity, CountsPickles()).wait(DUE)
        assert CountsPickles.pickled == 1


class FirstWorkerOnly(SchedulerPolicy):
    """A policy of a user's own: one worker takes every job, however busy."""

    def place(self, lane: SchedulerLane, load: SchedulerLoad) -> int | None:
        ready = [w for w in load.workers if w.ready and w.free(lane) > 0]
        return min((w.id for w in ready), default=None)

    def start(self, load: SchedulerLoad) -> int:
        return 1 if not load.workers else 0


class EverySyncLane(SchedulerPolicy):
    """A policy of a user's own: every job takes a sync slot, coroutines too."""

    def lane(self, fn: Callable[..., Any]) -> SchedulerLane:
        return SchedulerLane.SYNC


class TestPolicy:
    def test_a_coroutine_function_on_the_sync_lane_runs(self, rt: Runtime) -> None:
        """The lane is a slot to take: the job runs as its function is, a
        coroutine function on its worker's loop."""
        sched = Scheduler(rt, EverySyncLane(max_workers=1))
        assert sched.spawn(apid).wait(DUE) != os.getpid()

    def test_a_coroutine_function_on_the_sync_lane_takes_a_cancel(
        self, rt: Runtime
    ) -> None:
        """Cancelled as it runs, it ends with what it did: here it returns."""
        sched = Scheduler(rt, EverySyncLane(max_workers=1))
        report: Chan[int] = Chan(None)
        task = sched.spawn(areturns_once_stopped, report)
        drain(report, 1)
        task.cancel()
        assert task.wait(DUE) == "finished"

    def test_a_check_due_at_once_leaves_the_loop_to_others(self, rt: Runtime) -> None:
        """A policy whose next_check() keeps answering 0: the serving loop
        checks again at once, yet the other tasks on its loop still run. Once
        armed, the policy answers 0 until one has, or for SPIN_LIMIT checks."""
        spinning, armed, ran = threading.Event(), threading.Event(), threading.Event()
        checks = [0]  # since armed

        class ChecksAtOnce(SchedulerPolicy):
            def next_check(self, load: SchedulerLoad) -> float | None:
                spinning.set()
                if armed.is_set():
                    checks[0] += 1
                return None if ran.is_set() or checks[0] > SPIN_LIMIT else 0.0

        Scheduler(rt, ChecksAtOnce())
        assert spinning.wait(DUE)

        async def mark() -> None:
            ran.set()

        armed.set()
        rt.spawn(mark)
        assert ran.wait(DUE)
        assert checks[0] <= SPIN_LIMIT, "the loop ran nothing else while it spun"

    def test_a_check_due_at_once_still_takes_a_stop(self, rt: Runtime) -> None:
        """A policy whose next_check() keeps answering 0: a stop of the
        scheduler meanwhile ends its serving task. Once armed, the policy
        answers 0 for SPIN_LIMIT checks."""
        spinning, armed = threading.Event(), threading.Event()
        checks = [0]  # since armed

        class ChecksAtOnce(SchedulerPolicy):
            def next_check(self, load: SchedulerLoad) -> float | None:
                spinning.set()
                if armed.is_set():
                    checks[0] += 1
                return None if checks[0] > SPIN_LIMIT else 0.0

        sched = Scheduler(rt, ChecksAtOnce())
        assert spinning.wait(DUE)
        armed.set()
        assert sched.cancel().join(DUE)
        assert checks[0] <= SPIN_LIMIT, "the stop waited for the spin to end"

    def test_a_policy_of_ones_own_decides(self, rt: Runtime) -> None:
        sched = Scheduler(rt, FirstWorkerOnly(max_workers=4, sync_slots=4))
        report: Chan[int] = Chan(None)
        gate: Chan[None] = Chan(0)
        tasks = [sched.spawn(held, report, gate) for _ in range(4)]
        assert len(set(drain(report, 4))) == 1
        gate.close()
        for t in tasks:
            t.wait(DUE)
