# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pool: long-lived workers running submitted jobs from a bounded queue. Built
on a Group of workers looping on a shared jobs Chan. A job has one owner at
a time, and the Chan hands it over: the worker that receives a job ends it.
cancel() and stop() only stop tokens, so no state is shared under a lock."""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
from collections.abc import Callable
from types import TracebackType
from typing import Any, final

from .chan import Chan, select
from .chan import ClosedError as ChanClosedError
from .chan import Recv as ChanRecv
from .core.task import Spawner, _Running, _running
from .current import _current
from .errors import StoppedError
from .group import Group
from .stop import StopToken


@final
class Job:
    """A job submitted to a Pool, as submit() returns it: its result, and
    a cancel of it queued or running. Not to be subclassed.

    Its outcome is written by its owner alone, the worker that received it,
    before that worker closes the job's done channel; result() reads it only
    once the channel is closed."""

    __slots__ = (
        "_fn",
        "_args",
        "_token",
        "_done",
        "_result",
        "_error",
        "_error_tb",
    )
    _fn: Callable[..., Any] | None
    _args: tuple[Any, ...]
    _token: StopToken  # the job's: cancel() stops it, the function sees it
    _done: Chan[None]  # closed as the job ends; nothing is sent on it
    _result: Any
    _error: BaseException | None
    _error_tb: TracebackType | None

    def __init__(self) -> None:
        """Refused: a Job comes from Pool.submit(), as a Task from
        Runtime.spawn().

        Raises:
            TypeError: Always.
        """
        raise TypeError("a Job comes from Pool.submit()")

    @classmethod
    def _of(
        cls, fn: Callable[..., Any], args: tuple[Any, ...], token: StopToken
    ) -> Job:
        """A job calling *fn*(*args*) under *token*; for Pool.submit()."""
        job = object.__new__(cls)
        job._fn, job._args = fn, args
        job._token = token
        job._done = Chan(0)
        job._result, job._error, job._error_tb = None, None, None
        return job

    def result(self, timeout: float | None = None) -> Any:
        """Wait up to *timeout* seconds for the job to end.

        Returns:
            What the job's function returned.

        Raises:
            TimeoutError: If it has not ended in time.
            StoppedError: If it was cancelled before it ran, or if the
                calling task is told to stop meanwhile; and as the function
                raised it, a running job cancelled that ends with it.
            BaseException: Whatever the job's function raised.
        """
        with contextlib.suppress(ChanClosedError):
            self._done.recv(timeout=timeout)
        if self._error is not None:
            # Raised from its traceback as recorded: raised again as is, each
            # result() would add its caller's frames to it
            raise self._error.with_traceback(self._error_tb)
        return self._result

    def cancel(self) -> None:
        """Cancel the job by stopping its token, and return at once. A job
        no worker has reached never runs: the worker that does ends it, and
        result() raises StoppedError. A running job's function sees the
        token (this_task().token) and ends on it."""
        self._token.stop()

    def done(self) -> bool:
        """True once the job has ended: returned, raised, or cancelled and
        reached by a worker."""
        try:
            self._done.recv(timeout=0)
        except ChanClosedError:
            return True
        except TimeoutError:
            pass
        return False

    def _run(self, worker: StopToken) -> None:
        """Run the job on the worker that received it, its owner, whose
        token is *worker*; end it with what it returned or raised. One
        cancelled before, or reached by a stopped worker, does not run."""
        if self._token.is_set() or worker.is_set():
            self._end(None, StoppedError("the job was cancelled before it ran"))
            return
        assert self._fn is not None, "a job runs once"
        # While the job runs, a stop of the worker stops the job too
        unlink = worker._on_stop(self._token.stop)
        result: Any = None
        error: BaseException | None = None
        try:
            result = _job_context(self._token).run(self._fn, *self._args)
        except BaseException as e:
            # Its outcome, as a task's would be: the worker goes on
            error = e
        unlink()
        self._end(result, error)

    def _end(self, result: Any, error: BaseException | None) -> None:
        """End the job with *result* or *error*: its owner's last act."""
        self._result, self._error = result, error
        self._error_tb = None if error is None else error.__traceback__
        # What it held goes with it: a held handle keeps only its outcome
        self._fn, self._args = None, ()
        self._token.detach()
        self._done.close()


def _job_context(token: StopToken) -> contextvars.Context:
    """A copy of the worker task's context in which that task's token is
    *token*: this_task() in the job is its worker, with the job's token,
    and a wait the job makes ends on the job's cancel."""
    running = _running()
    assert running is not None, "a worker runs as a task"
    worker = running.context
    job = dataclasses.replace(worker, token=token)
    # Not a field replace() copies: the runtime the worker spawns on
    object.__setattr__(job, "_spawner", worker._spawner)
    context = contextvars.copy_context()
    context.run(_current.set, _Running(job, running.task))
    return context


class Pool:
    """Workers running submitted jobs: *workers* tasks, each taking jobs
    from a shared queue of *queue* jobs and running them one at a time on
    its thread. submit() returns a Job at once, and waits while the queue is
    full; try_submit() refuses instead.

    close() takes no more jobs and lets the workers finish the queue; stop()
    cancels the jobs queued and running; wait() waits for the workers to
    end. The workers derive their tokens as the *spawner*'s spawn() does: a
    stop of the caller stops them, and the pool with them. A job's function
    is called on its worker's thread: a coroutine function is not awaited.

    Example:
        pool = Pool(this_task(), workers=4, queue=16)
        jobs = [pool.submit(fetch, url) for url in urls]
        pages = [job.result() for job in jobs]
        pool.close()
        pool.wait()
    """

    def __init__(
        self, spawner: Spawner, workers: int, *, queue: int = 0, name: str | None = None
    ) -> None:
        """A pool of *workers* tasks spawned on *spawner*, named *name*, and
        a queue of *queue* jobs (0: submit() waits for a worker). Returns once
        every worker runs: no pool takes jobs that no worker would run.

        Raises:
            ValueError: If *workers* is below 1 or *queue* negative.
            StoppedError: If the calling task is told to stop meanwhile.
            BaseException: The error a worker failed to start with, once the
                workers that did start have ended.
        """
        if workers < 1:
            raise ValueError(f"workers must be 1 or more, not {workers}")
        if queue < 0:
            raise ValueError(f"queue must be 0 or more, not {queue}")
        self._jobs: Chan[Job] = Chan(queue)
        # Every job's token derives from it: stop() cancels them all at once
        self._token = StopToken()
        # A send from each worker as it starts; never waits
        self._started: Chan[None] = Chan(workers)
        self._group = Group(spawner, name=name)
        for _ in range(workers):
            self._group.spawn(self._work)
        self._await_workers(workers)

    def submit(self, fn: Callable[..., Any], *args: Any) -> Job:
        """Queue *fn*(*args*) for a worker, waiting while the queue is full.

        Raises:
            RuntimeError: Once the pool is closed or stopped.
            StoppedError: If the calling task is told to stop while waiting.
        """
        job = Job._of(fn, args, self._token.child())
        self._offer(job, None)
        return job

    def try_submit(self, fn: Callable[..., Any], *args: Any) -> Job | None:
        """submit(), or None at once if the queue is full.

        Raises:
            As submit().
        """
        job = Job._of(fn, args, self._token.child())
        try:
            self._offer(job, 0)
        except TimeoutError:
            return None
        return job

    def close(self) -> None:
        """Take no more jobs; the workers run those queued, then end."""
        self._jobs.close()

    def stop(self) -> None:
        """Take no more jobs, and cancel those queued and running: each
        worker ends the jobs it receives with StoppedError, then ends.
        Returns at once."""
        self._token.stop()
        self._jobs.close()

    def wait(self, timeout: float | None = None) -> None:
        """Wait up to *timeout* seconds for the workers to end, after close()
        or stop().

        Raises:
            TimeoutError: If a worker is still running after *timeout*.
            StoppedError: If the calling task is told to stop meanwhile, or
                the pool's caller was.
        """
        self._group.wait(timeout=timeout)

    def _await_workers(self, workers: int) -> None:
        """Wait until each of *workers* has started, or one failed to.

        Raises:
            StoppedError: If the calling task is told to stop meanwhile.
            BaseException: The error a worker failed to start with, once the
                workers that did start have ended.
        """
        group = self._group
        cases = (
            ChanRecv(self._started),
            ChanRecv(group._failed),
            ChanRecv(group._owner_end),
        )
        for _ in range(workers):
            try:
                index, end = select(*cases)
            except ChanClosedError:
                break  # the group failed
            except StoppedError:
                # The caller stopped; workers spawned on another task's
                # context run on: end them, and the group, before raising
                self.stop()
                group._close()
                raise
            if index == 2:
                group._hand_back(end)  # its own task ended: wait() takes over
                break
        else:
            return
        # End the workers that started, and raise the group's error
        self.stop()
        group.wait()
        raise AssertionError("a failed group's wait() raises")

    def _offer(self, job: Job, timeout: float | None) -> None:
        """Hand *job* to the queue, which hands it to a worker.

        Raises:
            RuntimeError: Once the pool is closed or stopped.
            And as Chan.send() raises.
        """
        try:
            self._jobs.send(job, timeout=timeout)
        except BaseException as e:
            # Not queued: its token leaves the pool's
            job._token.detach()
            if isinstance(e, ChanClosedError):
                raise RuntimeError(
                    "the pool is closed: it takes no more jobs"
                ) from None
            raise

    def _work(self) -> None:
        """A worker: run each job it receives, until the queue is closed and
        drained. A stop of the worker stops the pool: it and the others then
        end the jobs left."""
        token = _running_token()
        self._started.send(None)
        while True:
            try:
                job = self._jobs.recv()
            except ChanClosedError:
                return
            except StoppedError:
                # Closed now: the receives left drain the queue without waiting
                self.stop()
                continue
            job._run(token)


def _running_token() -> StopToken:
    """The token of the task the caller runs in."""
    running = _running()
    assert running is not None, "a worker runs as a task"
    return running.context.token
