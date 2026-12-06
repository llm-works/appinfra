# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager: one task that holds every service's state and acts on one message
at a time, from one inbox. Nothing else writes that state, so nothing locks it."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Callable
from typing import Any

from ..log import Logger
from ..runtime import (
    Chan,
    ChanClosedError,
    NotRunningError,
    Promise,
    Scheduler,
    Spawner,
    StoppedError,
    TaskDone,
)
from .base import AsyncService, Service
from .errors import SetupError
from .facts import state_of
from .handles import awaited
from .lifecycle import run_async, run_sync, still_runs
from .messages import Admitted, Call, Op, Record, Reply, key_of, task_name
from .monitor import HealthConfig, start_monitor
from .registry import Registry
from .state import State, Verdict
from .verdicts import (
    NEVER_STARTED,
    final,
    lost,
    not_up,
    up_as_it_left,
)


class Manager:
    """What the manager task runs; built by Services, run by its task."""

    def __init__(
        self, lg: Logger, on: Spawner, inbox: Chan[Any], health: HealthConfig
    ) -> None:
        self._lg = lg
        self._on = on
        self._inbox = inbox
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
        if record.waiting_on is None:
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
        if parent is None or parent.told:
            refusal = StoppedError("its parent is stopping")
        if refusal is not None:
            self._answer(reply, error=refusal)
            return
        assert parent is not None
        record = self._registry.add(service, parent)
        # Its task is its parent's run's to spawn, as this answer arrives; if
        # it waits for a dependency, the task waits to begin
        record.launched = True
        if record.waiting_on is not None:
            record.go = Promise()
        parent.children[record] = None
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
        # A lost child's object, on the runtime: its thread is in this process
        return self._registry.refusal(service) or still_runs(service)

    def _launch(self, record: Record) -> None:
        """Have the spawner run *record*'s lifecycle, its end sent to the inbox."""
        service = record.service
        job = run_async if isinstance(service, AsyncService) else run_sync
        name = task_name(record.name, record.key)
        record.task = self._on.spawn(
            job, service, record.key, self._inbox, name=name, done=self._inbox
        )
        record.launched = True

    def _release(self) -> None:
        """Start every waiting service whose dependencies now run."""
        for record in self._registry.released():
            if record.go is not None:  # a child: its task is there, waiting to begin
                record.go.settle(None)
                continue
            try:
                self._launch(record)
            except Exception as e:  # the spawner refused it
                self._leave(record, State.FAILED, None, e)

    # -- what the tasks report ---------------------------------------------------------

    def moved(self, key: int, state: State) -> None:
        """A task reached *state*; one told to stop stays STOPPING."""
        record = self._registry.live(key)
        if record is None:
            return
        record.began = True
        if record.told:
            return
        record.facts.started.settle(None)
        if state == State.RUNNING:
            record.facts.healthy.settle(Verdict(state, None, None))
            self._release()

    def unhealthy(self, key: int, error: BaseException) -> None:
        """A health check raised: the check stopped the service, which fails."""
        record = self._registry.live(key)
        if record is None or record.told:
            return
        record.failure = error
        extra = {"service": record.name, "exception": error}
        self._lg.warning("service health check failed", extra=extra)
        self._tell(record)

    def _task_ended(self, end: TaskDone) -> None:
        """A service's task ended: it leaves, in the state its end gives."""
        # Matched by the key in its name: a child's task is spawned by its
        # parent's run, so its end is the first the manager sees of it
        key = key_of(end.name)
        record = None if key is None else self._registry.live(key)
        if record is None:
            return
        state, error = final(record, end)
        self._leave(record, state, end.result if error is None else None, error)

    def unspawned(self, key: int, error: BaseException) -> None:
        """A parent's run admitted a child whose task it could not spawn."""
        record = self._registry.live(key)
        if record is not None:
            self._leave(record, State.FAILED, None, error)

    def _leave(
        self, record: Record, state: State, result: Any, error: BaseException | None
    ) -> None:
        """*record* leaves in *state*: what waits for it is told."""
        verdict = Verdict(state, result, error)
        record.left = True
        self._registry.remove(record)
        if record.parent is not None:
            record.parent.children.pop(record, None)
        self._leave_with(list(record.children))
        record.children.clear()  # its run is over: nothing asks for them now
        if state == State.FAILED and record.failure is None:
            self._log_failure(record, error)
        record.facts.over.settle(verdict)
        # Ignored if it had come up
        record.facts.healthy.settle(up_as_it_left(record.name, verdict))
        self._refuse_go(record)

    def _leave_with(self, children: list[Record]) -> None:
        """Children whose task was never heard from leave as their parent does:
        taken in as its run's spawn() was cut short, or stopped before their
        first step, no end of theirs comes. One that began leaves by its own
        task's end, which may come after its parent's."""
        for child in children:
            if not (child.left or child.began):
                error = StoppedError(NEVER_STARTED)
                self._leave(child, State.STOPPED, None, error)

    def _log_failure(self, record: Record, error: BaseException | None) -> None:
        """Log why *record* failed."""
        failed_setup = isinstance(error, SetupError)
        message = "service failed to start" if failed_setup else "service failed"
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
        nothing ends, is LOST. Its task's end, when it comes, is ignored."""
        if record.left:
            return
        if record.task is not None:  # a child's task is its parent's run's
            record.task.kill()
        for child in list(record.children):
            self._give_up(child)
        # Judged by what the service is, not by Task.lost: a Scheduler's job
        # is lost in its worker, and its Task here does not say so
        if isinstance(record.service, AsyncService):
            self._leave(record, State.STOPPED, None, StoppedError())
        else:
            self._registry.lose(record)
            self._lg.warning("service lost", extra={"service": record.name})
            self._leave(record, State.LOST, None, lost(record))

    def late(self, key: int, timeout: float, reply: Reply) -> None:
        """A ready() wait of *timeout* seconds ran out: answer with why the
        service is not up, as an error to raise; None if it is up, or has left,
        by now."""
        record = self._registry.live(key)
        if record is None or state_of(record.facts) == State.RUNNING:
            self._answer(reply)
        else:
            self._answer(reply, not_up(record, timeout))

    def look(self, key: int, reply: Reply) -> None:
        """Answer with the service's state; None if it has left."""
        record = self._registry.live(key)
        self._answer(reply, None if record is None else state_of(record.facts))

    def _tell(self, record: Record) -> None:
        """Ask *record*'s service to stop; one not started yet leaves at once."""
        if record.told or record.left:
            return
        record.told = True
        if not record.launched:
            self._leave(record, State.STOPPED, None, StoppedError(NEVER_STARTED))
            return
        record.facts.stopping.settle(None)
        self._refuse_go(record)
        if record.task is not None:  # a child's task is its parent's: stopped there
            record.task.cancel()

    # -- shutdown ----------------------------------------------------------------------

    def shutdown(self, timeout: float, reply: Reply) -> None:
        """Refuse new services and stop the live ones, *timeout* seconds each;
        answered at once: the manager ends once every one is gone."""
        if self._closing is not None:
            self._answer(reply, error=RuntimeError("a shutdown is under way"))
            return
        for record in self._registry.waiting():
            self._tell(record)
        # In an empty context, off the manager's token: its stop would fail
        # the waits in there. The manager's end cancels it instead
        self._closing = asyncio.get_running_loop().create_task(
            self._stop_all(timeout), context=contextvars.Context()
        )
        self._answer(reply)

    async def _stop_all(self, timeout: float) -> None:
        """Stop every service, each once those that depend on it are gone; then
        close the inbox, which ends the manager."""

        def stop_ready() -> None:
            for record in order.get_ready():
                group.create_task(stop(record))

        async def stop(record: Record) -> None:
            await self._stop_in(timeout, record)
            order.done(record)
            stop_ready()

        try:
            order = self._registry.stop_order()
            async with asyncio.TaskGroup() as group:
                stop_ready()
        finally:
            self._inbox.close()

    async def _stop_in(self, timeout: float, record: Record) -> None:
        """Stop *record*'s service; given up on if it has not left by *timeout*."""
        self._tell(record)
        try:
            await awaited(record.facts.over, timeout)
        except TimeoutError:
            extra = {"service": record.name}
            self._lg.warning("service did not stop in time", extra=extra)
            self._give_up(record)
