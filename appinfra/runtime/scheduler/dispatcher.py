# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Scheduler's task runs: the one owner of its Fleet (fleet.py), its
workers, and its Board (board.py), its jobs.

Everything reaches it as an event on one Chan, handled in the order sent: a
job submitted or stopped by its Task, a worker ready, a job's end, a worker's
own. It routes each to its Fleet and Board."""

from __future__ import annotations

import asyncio
import contextlib
import math
import threading
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from ...log import Logger
from ..chan import Chan, ClosedError
from ..chan.stop import StopSignal
from ..core.loop import was_killed
from ..core.task import SpawnsFor, TaskDone, this_task
from ..core.uninterrupted import uninterrupted
from ..errors import StoppedError, TaskLostError
from .board import Board
from .fleet import Fleet, _RuntimeClosingError, _WorkersNeverReadyError
from .job import STOP, STOPPED, STOPS, SUBMIT, _Job
from .policy import Lane, Load, Policy
from .worker import DONE, LOST, READY, WAITS

# Seconds the serving loop waits at least for its policy's next check: a wait
# of 0 would not await, and a policy answering 0 again and again would hold
# the loop from every other task on it
_MIN_CHECK = 0.001

# Events of the dispatcher to its own task, from any thread
_KILL_WORKERS = "kill-workers"  # (_KILL_WORKERS,): its task was lost, by a kill
_WAKE = "wake"  # (_WAKE,): a worker's Task has ended, while its events are not read


def _soonest(waits: Iterable[float | None]) -> float | None:
    """The shortest of *waits*, _MIN_CHECK at least; None if there is none."""
    # One a thread's receive refuses (OverflowError), infinite or past
    # TIMEOUT_MAX, is none
    due = [w for w in waits if w is not None and w < threading.TIMEOUT_MAX]
    return max(min(due), _MIN_CHECK) if due else None


def _unwatched(_: Load) -> None:
    """Dispatcher's on_load, when nothing follows its load."""


def _unheard() -> None:
    """Dispatcher's on_down, when nothing is told it shut down."""


class Dispatcher:
    """A Scheduler's Fleet and Board, changed by its task alone.

    run() or run_on_thread() is that task's call, for a task on the loop or
    on a thread. ended() or ended_on_thread() is to be registered on that
    task's _on_end(), and returned() on its _when_returned(): between them,
    every job ends, whenever the task ends. From any thread: ``snapshot``,
    the load it saw last, and ``down``."""

    # Its task's own stop, set as run() begins: read on that task alone
    _stop: StopSignal

    def __init__(
        self,
        lg: Logger,
        rt: SpawnsFor,
        *,
        policy: Policy,
        name: str,
        events: Chan[Any],
        spawner: SpawnsFor,
        worker: Callable[..., None],
        on_load: Callable[[Load], None] = _unwatched,
        on_down: Callable[[], None] = _unheard,
    ) -> None:
        """Serve *events* on *rt* per *policy*. Each worker process runs
        *worker*, and what a job there spawns goes to *spawner*. On its task,
        *on_load* gets each load whose waiting tasks or workers changed, and
        *on_down* is called once it shuts down, before it fails a job for
        that; neither may block or raise."""
        self._lg = lg
        self._policy = policy
        # SUBMIT and STOP from a job's Task; READY, DONE and each worker's
        # own TaskDone from the workers
        self._events = events
        self._fleet = Fleet(
            lg,
            rt,
            policy=policy,
            name=name,
            events=events,
            spawner=spawner,
            worker=worker,
        )
        self._board = Board(lg, policy, self._fleet)
        # What it shut down with, None until then (down): what a job ends
        # with that its stop ended
        self._down_error: BaseException | None = None
        self._drained = False  # shut down, and every worker has ended
        self._gone_run = False  # _gone() has ended the jobs left
        # What it failed with, not a stop: run() raises it once drained
        self._failure: BaseException | None = None
        self._snapshot = Load(Fleet.now(), dict.fromkeys(Lane, 0), (), 0)
        self._on_load = on_load
        self._on_down = on_down

    @property
    def snapshot(self) -> Load:
        """The load its task saw last."""
        return self._snapshot

    def _publish(self, load: Load) -> None:
        """Make *load* the snapshot, telling on_load if it changed."""
        seen, self._snapshot = self._snapshot, load
        if (load.queued, load.workers) != (seen.queued, seen.workers):
            self._on_load(load)

    @property
    def down(self) -> bool:
        """True once it shut down: nothing is placed any more."""
        return self._down_error is not None

    # Its stop reaches it as StoppedError from its wait for an event: a
    # cancel would end it at an await of its shutdown
    @uninterrupted
    async def run(self) -> None:
        """Handle the events until stopped, then shut down and drain. Raises
        what it failed with, once drained: its jobs end with the same."""
        stop = self._stop = this_task().stop
        try:
            with self._failing():
                self._dispatch()
                while not self.down:
                    wait = self._next_wait()  # a policy's error is a failure
                    try:
                        event = await self._events.arecv(timeout=wait, stop=stop)
                    except TimeoutError:  # The policy's next check is due
                        event = None
                    except StoppedError:  # This task stopped
                        break
                    self._turn(event, stop)
        finally:
            self._shut_down(StoppedError(STOPPED))
            await self._until_drained()
        if self._failure is not None:
            raise self._failure

    def run_on_thread(self) -> None:
        """run(), for a task on a thread: it blocks where run() awaits."""
        stop = self._stop = this_task().stop
        try:
            with self._failing():
                self._dispatch()
                while not self.down:
                    wait = self._next_wait()
                    try:
                        event = self._events.recv(timeout=wait, stop=stop)
                    except TimeoutError:
                        event = None
                    except StoppedError:
                        break
                    self._turn(event, stop)
        finally:
            self._shut_down(StoppedError(STOPPED))
            self._drain_on_thread()
        if self._failure is not None:
            raise self._failure

    def ended(self, done: TaskDone) -> None:
        """The task has ended, on any thread: what is left of it goes. Not if
        it was lost: its drain may still run on the loop, and settles the jobs
        as it ends; as the runtime ends the jobs' Tasks are lost with it."""
        if not isinstance(done.error, TaskLostError):
            self._gone()

    def ended_on_thread(self, done: TaskDone) -> None:
        """ended(), for a task on a thread: lost, its call runs on, is told
        to kill its workers, and settles the jobs as its drain ends."""
        if not isinstance(done.error, TaskLostError):
            self._gone()
            return
        # A thread's kill loses it, and does nothing else to it: its call,
        # which alone may touch the workers, hears of it as an event
        with contextlib.suppress(ClosedError):
            self._events.send((_KILL_WORKERS,), timeout=0)

    def returned(self) -> None:
        """The task's call has ended, or will never run: to be registered on
        that task's _when_returned(). A call stopped before its first step, then
        lost, never settled the jobs, nor did ended(): this does."""
        if not self._gone_run:
            self._gone()

    def _next_wait(self) -> float | None:
        """Seconds until the policy's next check or a worker's ready deadline,
        whichever comes first; None if there is neither."""
        return _soonest(
            [self._policy.next_check(self._board.load()), *self._fleet.ready_waits()]
        )

    def _soonest_ready(self) -> float | None:
        """Seconds until the first ready deadline, for a drain; None if none."""
        return _soonest(self._fleet.ready_waits())

    def _turn(self, event: Any, stop: StopSignal) -> None:
        """Handle *event*, None if a check came due instead; one that comes
        with *stop* set hands out no job."""
        if event is not None:
            self._handle(event, stop)
        self._kill_late(lambda queued: self._handle(queued, stop), draining=False)
        self._fleet.retire(self._board.load())
        self._publish(self._board.load())

    def _handle(self, event: Any, stop: StopSignal) -> None:
        """Handle *event*; one that comes with *stop* set hands out no job."""
        if stop.is_set():
            self._shut_down(StoppedError(STOPPED))
        self._on(event)

    def _kill_late(self, handle: Callable[[Any], None], *, draining: bool) -> None:
        """Kill each worker past its ready deadline, the events queued handled
        first with *handle*: its end fails its jobs with the deadline's error,
        and is counted as Fleet.count_unready() says. Serving, not once shut
        down: the drain then does it, *draining*."""
        late = self._fleet.late()
        if not late:
            return
        # A READY queued meanwhile came in time: the events already queued are
        # handled first, only those, so that a steady flow cannot hold it off
        for _ in range(len(self._events)):
            try:
                event = self._events.recv(timeout=0)
            except (ClosedError, TimeoutError):
                break
            handle(event)
        if draining or not self.down:
            # Only those late before: one late since may have a READY queued
            # meanwhile, which the next turn hears first
            unready = self._fleet.unready()
            self._fleet.kill_overdue([w for w in late if w in unready])

    @contextlib.contextmanager
    def _failing(self) -> Iterator[None]:
        """What ends the serving: each failure shuts the scheduler down."""
        try:
            yield
        except _WorkersNeverReadyError as e:
            self._fail(e.cause, str(e))
        except _RuntimeClosingError:
            # A worker wanted as the runtime shuts down or fails, this task
            # not stopped yet: the stop, which the serving carries out
            pass
        except Exception as e:  # The scheduler cannot go on: its jobs fail with it
            self._fail(e, "scheduler failed")

    async def _until_drained(self) -> None:
        """Wait, through any cancel, until every worker has ended (_drain())."""
        loop = asyncio.get_running_loop()
        # Its kill may have come as the cancel that ended its loop, or comes
        # as one while it waits here
        self._kill_if_killed()
        # A drain cancelled before its first step never ran: start it again
        while not self._drained:
            draining = loop.create_task(self._drain())
            await _until_ended(draining, self._kill_if_killed)

    def _kill_if_killed(self) -> None:
        """Hard-stop every worker if this task, on the loop, was."""
        if was_killed():
            self._fleet.kill_all()

    async def _drain(self) -> None:
        """Handle the workers' events once shut down, until every worker has
        ended; one hung in its start is killed at its ready deadline."""
        try:
            while self._fleet.workers:
                try:
                    event = await self._events.arecv(timeout=self._soonest_ready())
                except asyncio.CancelledError:
                    continue
                except TimeoutError:  # No event meanwhile, a READY neither
                    self._fleet.kill_overdue(self._fleet.late())
                    continue
                self._on(event)
                self._kill_late(self._on, draining=True)  # through a steady flow too
                self._publish(self._board.load())
        except Exception as e:
            self._drain_failed(e)
            # Its events are no longer to be trusted: their Tasks' ends are
            await self._until_workers_ended()
        finally:
            self._drain_ended()

    def _drain_on_thread(self) -> None:
        """_drain(), for run_on_thread(): its kill comes as an event."""
        try:
            while self._fleet.workers:
                try:
                    event = self._events.recv(timeout=self._soonest_ready())
                except TimeoutError:  # No event meanwhile, a READY neither
                    self._fleet.kill_overdue(self._fleet.late())
                    continue
                self._on(event)
                self._kill_late(self._on, draining=True)  # through a steady flow too
                self._publish(self._board.load())
        except Exception as e:
            self._drain_failed(e)
            self._until_workers_ended_on_thread()
        finally:
            self._drain_ended()

    def _drain_failed(self, error: Exception) -> None:
        """Log *error*: what the scheduler failed with, if nothing before it."""
        count, task_ids = self._board.first_task_ids()
        self._lg.warning(
            "scheduler drain failed",
            extra={"exception": error, "jobs": count, "task_ids": task_ids},
        )
        self._failure = self._failure or error

    def _drain_ended(self) -> None:
        self._gone()
        self._publish(self._board.load())
        self._drained = True

    async def _until_workers_ended(self) -> None:
        """Wait, through any cancel, until each worker's Task has ended."""
        self._fleet.kill_unready()
        for w in list(self._fleet.workers.values()):
            while True:
                try:
                    await w.task.ajoin()
                    break
                except asyncio.CancelledError:
                    continue

    def _until_workers_ended_on_thread(self) -> None:
        """_until_workers_ended(), for run_on_thread(): its kill still comes
        as an event, and each worker's end as one after its Task has ended."""
        self._fleet.kill_unready()
        workers = list(self._fleet.workers.values())
        for w in workers:
            w.task._on_end(self._wake)
        with contextlib.suppress(ClosedError):
            while any(w.task.alive() for w in workers):
                if self._events.recv() == (_KILL_WORKERS,):
                    self._fleet.kill_all()

    def _wake(self, _: TaskDone) -> None:
        """End a wait for an event, from any thread: there is something to see."""
        with contextlib.suppress(ClosedError):
            self._events.send((_WAKE,), timeout=0)

    def _gone(self) -> None:
        """The task ends, or has: no event is read any more, and a job not
        ended ends as stopped, or with what the scheduler failed with, one
        never taken included."""
        self._gone_run = True
        # A failure while draining came after the shutdown's error was set
        error = self._failure or self._down_error or StoppedError(STOPPED)
        self._events.close()
        while True:
            try:
                event = self._events.recv(timeout=0)
            except (ClosedError, TimeoutError):
                break
            if not isinstance(event, TaskDone) and event[0] == SUBMIT:
                self._board.finish(event[1], None, error)
        self._board.fail_all(error)

    def _on(self, event: Any) -> None:
        """Handle an event: a worker ready, a job's end or a worker's own; a
        job submitted or stopped by its Task."""
        if isinstance(event, TaskDone):
            self._worker_ended(event)
        elif event[0] == READY:
            self._worker_ready(event[1])
        elif event[0] == DONE:
            _, jid, result, error = event
            self._job_done(jid, result, error)
        elif event[0] == LOST:
            self._board.lost(event[1])
        elif event[0] == WAITS:
            self._board.waits(event[1], event[2])
        elif event[0] == SUBMIT:
            self._submit(event[1])
        elif event[0] == STOP:
            self._board.stop(event[1], event[2], event[3])
        elif event[0] == _KILL_WORKERS:
            self._fleet.kill_all()
        if not self.down:
            self._dispatch()

    def _submit(self, job: _Job) -> None:
        """Hand *job* to the board, unless shut down or stopped: it ends then."""
        if self.down or self._stop.is_set():
            # What the others no worker had ended with: a failure's error too
            error = self._down_error or StoppedError(STOPPED)
            self._board.finish(job, None, error)
            return
        self._board.submit(job)

    def _dispatch(self) -> None:
        """Start workers, then place the waiting jobs the policy finds one for."""
        # Workers first: place() then sees the ones coming up for the waiting
        for _ in range(self._policy.start(self._board.load())):
            self._fleet.start()
        self._board.place()
        self._publish(self._board.load())

    def _worker_ready(self, wid: int) -> None:
        """Mark worker *wid* ready; a dedicated one gets its job, or is closed."""
        w = self._fleet.ready(wid)
        if w is not None:
            self._board.worker_ready(w)

    def _job_done(self, jid: int, result: Any, error: BaseException | None) -> None:
        """End job *jid* with its outcome: once shut down, a stop is that."""
        if self._down_error is not None and isinstance(error, STOPS):
            error = self._down_error
        self._board.done(jid, result, error)

    def _worker_ended(self, end: TaskDone) -> None:
        """Fail the ended worker's unfinished jobs, and count it if it ended
        before it was ready (Fleet.count_unready)."""
        w = self._fleet.ended(end)
        if w is None:
            return
        error = w.late_error or end.error or RuntimeError(f"worker {w.id} exited")
        if self._down_error is not None:
            error = self._down_error
        self._board.worker_ended(w, error, end.error)
        if not self.down:  # else stopped before it was ready: not one that cannot start
            self._fleet.count_unready(w, error)

    def _fail(self, error: BaseException, message: str) -> None:
        """Log *error* and shut down with it, unless shut down already."""
        if self.down:
            return
        self._lg.warning(message, extra={"exception": error})
        self._failure = error
        self._shut_down(error)

    def _shut_down(self, error: BaseException) -> None:
        """Once: tell every worker to stop, and kill those still starting; fail
        with *error* jobs no worker has."""
        if self.down:
            return
        self._down_error = error
        self._on_down()
        self._board.fail_unplaced(error)
        self._fleet.kill_unready()
        for w in self._fleet.workers.values():
            w.task.cancel(math.inf)  # a worker drains its jobs: no deadline
        self._publish(self._board.load())


async def _until_ended(
    future: asyncio.Future[Any], on_cancel: Callable[[], None]
) -> None:
    """Await until *future* is done, through any cancel of the awaiting task,
    calling *on_cancel* for each."""
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            on_cancel()
