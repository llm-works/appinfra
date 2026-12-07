# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager: one task that starts and stops every service, acting on one message
at a time, from one inbox. Nothing else uses its records, so nothing locks them."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Callable, Iterator
from typing import Any

from ..log import Logger
from ..runtime import (
    Chan,
    ChanClosedError,
    NotRunningError,
    ProcessExitError,
    Promise,
    Scheduler,
    Spawner,
    StoppedError,
    TaskDone,
)
from .base import AsyncService, Service
from .errors import HealthCheckError, SetupError
from .facts import state_of
from .handles import awaited
from .lifecycle import run_async, run_sync
from .messages import Admitted, Call, Op, Reply, key_of, task_name
from .monitor import HealthConfig, start_monitor
from .registry import Record, Registry
from .running import runs_as, still_runs
from .state import State, Verdict
from .verdicts import (
    NEVER_STARTED,
    abandoned,
    final,
    never_started,
    not_up,
    up_as_it_left,
)

# Seconds the reports of children that have ended are given at least, however
# short the time services are given to stop: they are on their way
_REPORTS_TAKE = 1.0


class Manager:
    """What the manager task runs; built by Services, run by its task."""

    def __init__(
        self,
        lg: Logger,
        on: Spawner,
        inbox: Chan[Any],
        stop_timeout: float,
        health: HealthConfig,
    ) -> None:
        self._lg = lg
        self._on = on
        self._inbox = inbox
        self._stop_timeout = stop_timeout
        self._health = health
        self._registry = Registry()
        self._closing: asyncio.Task[None] | None = None  # a shutdown under way
        # Each Op is done by the method of its name
        self._ops: dict[Op, Callable[..., None]] = {
            op: getattr(self, op.value) for op in Op
        }

    def _act(self, message: Call | TaskDone) -> None:
        """Act on one message: a task's end, or a call of an op."""
        if isinstance(message, TaskDone):
            self._task_ended(message)
        elif message.reply is None:
            self._ops[message.op](*message.args)
        else:
            self._call(message.op, message.args, message.reply)

    def _call(self, op: Op, args: tuple[Any, ...], reply: Reply) -> None:
        """Call *op*, which answers *reply*; one that raises, a service's own
        code failing in it say, answers with that error, and the manager goes on."""
        try:
            self._ops[op](*args, reply)
        except Exception as e:
            self._lg.warning(
                "services request failed", extra={"op": op.value, "exception": e}
            )
            with contextlib.suppress(RuntimeError):  # it answered before it raised
                self._answer(reply, error=e)

    async def run(self) -> None:
        """Take messages until a shutdown has stopped every service, or a stop."""
        # The services spawned on this process copy this task's context, and
        # with it the monitor; it stops as this task ends. A Scheduler's
        # services run in its workers, on the monitors its hooks start
        if not isinstance(self._on, Scheduler):
            start_monitor(self._health)
        try:
            async for message in self._inbox:  # closed once a shutdown is done
                self._act(message)
            if self._closing is not None:
                await self._closing  # raises what it failed with
        except Exception as e:
            self._lg.warning("services manager failed", extra={"exception": e})
            raise
        finally:
            self._close()

    def _close(self) -> None:
        """The manager has ended: refuse what was asked, and fail every wait."""
        if self._closing is not None:
            self._closing.cancel()  # ignored once it is done
        self.refuse()
        error = NotRunningError("services are closed")
        for record in self._registry.records():
            # Nothing will settle them now: no wait is left on any
            facts = record.facts
            waited_on = (facts.started, facts.healthy, facts.stopping, facts.over)
            for promise in (record.go, *waited_on):
                if promise is not None:
                    promise.fail(error)

    def refuse(self) -> None:
        """Close the inbox, and refuse what was asked there and not answered."""
        self._inbox.close()
        error = NotRunningError("services are closed")
        while True:
            try:
                message = self._inbox.recv(timeout=0)
            except (ChanClosedError, TimeoutError):
                break
            if isinstance(message, Call) and message.reply is not None:
                self._answer(message.reply, error=error)

    def _answer(
        self, reply: Reply, value: Any = None, error: BaseException | None = None
    ) -> None:
        """Answer *reply* with *value*, or fail it with *error*; never waits,
        wherever its caller is."""
        if error is None:
            reply.answer(value)
        else:
            reply.fail(error)

    # -- spawning ----------------------------------------------------------------------

    def spawn(self, service: Service, reply: Reply) -> None:
        """Take *service* in, started now or once its dependencies run; answer
        with its facts."""
        refusal = self._refusal(service)
        if refusal is not None:
            self._answer(reply, error=refusal)
            return
        record = self._registry.add(service, None)
        if not self._registry.waits(record):
            try:
                self._launch(record)
            except Exception as e:  # the spawner refused it
                self._registry.remove(record)
                self._answer(reply, error=e)
                return
        self._answer(reply, record.facts)

    def admit(self, parent_key: int, service: Service, reply: Reply) -> None:
        """Take in a child its parent's run spawns; answer with an Admitted."""
        parent = self._registry.live(parent_key)
        refusal = self._refusal(service)
        if parent is None or parent.facts.stopping.is_settled():
            refusal = StoppedError("its parent is stopping")
        if refusal is not None:
            self._answer(reply, error=refusal)
            return
        assert parent is not None
        record = self._registry.add(service, parent)
        # Its task is its parent's run's to spawn, as this answer arrives; if
        # it waits for a dependency, the task waits to begin
        if self._registry.waits(record):
            record.go = Promise()
        self._answer(reply, Admitted(record.facts, record.go))

    def _refuse_go(self, record: Record) -> None:
        """A child stopped while it waits to begin: its task is told, and ends."""
        if record.go is not None:
            record.go.fail(StoppedError(NEVER_STARTED))
        self._registry.unwait(record)

    def _refusal(self, service: Service) -> Exception | None:
        """Why *service* may not be taken in; None if it may."""
        if self._closing is not None:
            return NotRunningError("services are stopping")
        # An earlier run of the object that left with its task still alive:
        # lost on its thread, or killed and not yet ended
        return self._registry.refusal(service) or still_runs(service)

    def _launch(self, record: Record) -> None:
        """Have the spawner run *record*'s lifecycle, its end sent to the inbox."""
        service = record.service
        job = run_async if isinstance(service, AsyncService) else run_sync
        name = task_name(record.name, record.key)
        record.task = self._on.spawn(
            job, service, record.facts, self._inbox, name=name, done=self._inbox
        )

    def _release(self) -> None:
        """Start every waiting service whose dependencies now run."""
        for record in self._registry.released():
            if record.go is not None:  # a child: its task is there, waiting to begin
                record.go.settle(None)
                continue
            try:
                self._launch(record)
            except Exception as e:  # the spawner refused it
                self._leave(record, Verdict(State.FAILED, None, e))

    # -- what the tasks report ---------------------------------------------------------

    def changed(self) -> None:
        """A run settled a fact of its own: what waited on it may start."""
        self._release()

    def check_failed(self, key: int, error: HealthCheckError) -> None:
        """A service's health check failed with *error*, and its run is being
        stopped: logged now, as that may take long."""
        record = self._registry.live(key)
        if record is not None:  # else it was logged as the service left
            record.check_logged = True
            self._log_failure(record, error)

    def _task_ended(self, end: TaskDone) -> None:
        """A service's task ended: it leaves, in the state its end gives."""
        # Matched by the key in its name: a child's task is spawned by its
        # parent's run, so its end is the first the manager sees of it
        key = key_of(end.name)
        record = None if key is None else self._registry.live(key)
        if record is None:
            return
        state, error = final(record.facts, end)
        verdict = Verdict(state, end.result if error is None else None, error)
        # On a Scheduler only: elsewhere it is the run's own, of a process task
        if isinstance(error, ProcessExitError) and isinstance(self._on, Scheduler):
            self._worker_died(record, error)
        elif self._registry.has_children(record):
            # They ended before it did, but a worker's reports come in any order
            record.ended = verdict
            wait = max(self._stop_timeout, _REPORTS_TAKE)
            asyncio.get_running_loop().call_later(wait, self._overdue, record)
        else:
            self._leave(record, verdict)

    def _overdue(self, record: Record) -> None:
        """*record* ended long enough ago: give up on the children whose ends
        have not come, if any."""
        if not record.facts.over.is_settled():
            extra = {"service": record.name}
            self._lg.warning("service's children did not report in time", extra=extra)
            self._give_up(record)

    def _worker_died(self, record: Record, error: ProcessExitError) -> None:
        """*record*'s worker died, and with it its children, whose ends nothing
        is left to report: they fail with it."""
        for each in self._children_first(record):
            self._leave(each, Verdict(State.FAILED, None, error))

    def _children_first(self, record: Record) -> Iterator[Record]:
        """*record*'s tree, each after its children, unless it left with the
        last of them."""
        for each in reversed(self._registry.tree(record)):
            if self._registry.live(each.key) is not None:
                yield each

    def unspawned(self, key: int, error: BaseException) -> None:
        """A parent's run had a child taken in whose task it did not spawn:
        stopped meanwhile, or the spawn failed with *error*."""
        record = self._registry.live(key)
        if record is None:
            return
        if isinstance(error, (StoppedError, asyncio.CancelledError)):
            self._leave(record, never_started())
        else:
            self._leave(record, Verdict(State.FAILED, None, error))

    def _leave(self, record: Record, verdict: Verdict) -> None:
        """*record* leaves with *verdict*; after it, each service above it that
        has ended, and only waited for the last of its children to leave."""
        self._left(record, verdict)
        parent = record.parent
        while parent is not None and parent.ended is not None:
            if self._registry.has_children(parent):
                break
            self._left(parent, parent.ended)
            parent = parent.parent

    def _left(self, record: Record, verdict: Verdict) -> None:
        """*record* has left with *verdict*: what waits for it is told."""
        self._registry.remove(record)
        logged = record.check_logged and isinstance(verdict.error, HealthCheckError)
        if verdict.state == State.FAILED and not logged:
            self._log_failure(record, verdict.error)
        record.facts.over.settle(verdict)
        # Ignored if it had come up
        record.facts.healthy.settle(up_as_it_left(record.name, verdict))
        self._refuse_go(record)

    def _log_failure(self, record: Record, error: BaseException | None) -> None:
        """Log why *record* failed."""
        message = "service failed"
        if isinstance(error, SetupError):
            message = "service failed to start"
        elif isinstance(error, HealthCheckError):
            message = "service health check failed"
        self._lg.warning(message, extra={"service": record.name, "exception": error})

    # -- callers' requests -------------------------------------------------------------

    def stop(self, key: int, reply: Reply) -> None:
        """Tell the service to stop, unless it has left; answered at once."""
        record = self._registry.live(key)
        if record is not None:
            self._tell(record)
        self._answer(reply)

    def give_up(self, key: int, reply: Reply) -> None:
        """A stop() ran out: give up on the service; answer True, or False if
        it has left by now."""
        record = self._registry.live(key)
        if record is not None:
            self._give_up(record)
        self._answer(reply, record is not None)

    def _give_up(self, record: Record) -> None:
        """*record* did not stop in time: kill its task, and it leaves now, its
        children with it. One on a loop is STOPPED; one on a thread, which
        nothing ends, is ABANDONED. Its task's end, when it comes, is ignored."""
        if record.facts.over.is_settled():
            return
        if record.task is not None:  # a child's task is its parent's run's
            record.task.kill()
            # Its name is free from now on, and its object not: until the
            # task has ended. A child's is remembered by the run that spawned it
            runs_as(record.service, record.task)
        for each in self._children_first(record):
            self._given_up(each)

    def _given_up(self, record: Record) -> None:
        """*record* leaves without having stopped."""
        # Judged by what the service is, not by Task.lost: a Scheduler's job
        # is lost in its worker, and its Task here does not say so
        if isinstance(record.service, AsyncService):
            self._leave(record, Verdict(State.STOPPED, None, StoppedError()))
        else:
            self._lg.warning("service abandoned", extra={"service": record.name})
            error = abandoned(record.name)
            self._leave(record, Verdict(State.ABANDONED, None, error))

    def late(self, key: int, timeout: float, reply: Reply) -> None:
        """A healthy() wait of *timeout* seconds ran out: answer with why the
        service is not up, as an error to raise; None if it is up, or has left,
        by now."""
        record = self._registry.live(key)
        if record is None or state_of(record.facts) == State.RUNNING:
            self._answer(reply)
        else:
            waiting_on = self._registry.waiting_on(record)
            self._answer(reply, not_up(record.facts, waiting_on, timeout))

    def look(self, key: int, reply: Reply) -> None:
        """Answer with the service's state; None if it has left."""
        record = self._registry.live(key)
        self._answer(reply, None if record is None else state_of(record.facts))

    def _tell(self, record: Record) -> None:
        """Ask *record*'s service to stop, its children with it; one with no
        task yet, waiting for a dependency, leaves at once."""
        facts = record.facts
        if facts.stopping.is_settled() or facts.over.is_settled():
            return
        if record.parent is None and record.task is None:
            self._leave(record, never_started())
            return
        # The task's token stops its children's: they are asked to stop too
        for each in self._registry.tree(record):
            each.facts.stopping.settle(None)
            self._refuse_go(each)
        if record.task is not None:  # a child's task is its parent's: stopped there
            record.task.cancel()

    # -- shutdown ----------------------------------------------------------------------

    def shutdown(self, reply: Reply) -> None:
        """Refuse new services and stop the live ones, unless a shutdown does
        already; answered at once: the manager ends once every one is gone."""
        if self._closing is not None:
            self._answer(reply)
            return
        for record in self._registry.waiting():
            self._tell(record)
        # In an empty context, off the manager's token: its stop would fail
        # the waits in there. The manager's end cancels it instead
        self._closing = asyncio.get_running_loop().create_task(
            self._stop_all(), context=contextvars.Context()
        )
        self._answer(reply)

    async def _stop_all(self) -> None:
        """Stop every service, each once those that depend on it are gone; then
        close the inbox, which ends the manager."""

        def stop_ready() -> None:
            for record in order.get_ready():
                group.create_task(stop(record))

        async def stop(record: Record) -> None:
            await self._stop_in_time(record)
            order.done(record)
            stop_ready()

        try:
            order = self._registry.stop_order()
            async with asyncio.TaskGroup() as group:
                stop_ready()
        finally:
            self._inbox.close()

    async def _stop_in_time(self, record: Record) -> None:
        """Stop *record*'s service; given up on if it has not left by its timeout."""
        self._tell(record)
        try:
            await awaited(record.facts.over, self._stop_timeout)
        except TimeoutError:
            extra = {"service": record.name}
            self._lg.warning("service did not stop in time", extra=extra)
            self._give_up(record)
