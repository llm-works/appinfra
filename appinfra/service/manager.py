# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The manager: one task that holds every service's state and acts on one message
at a time, from one inbox. Nothing else writes that state, so nothing locks it."""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import Callable
from typing import Any, NamedTuple

from ..log import Logger
from ..runtime import (
    Chan,
    ChanClosedError,
    NotRunningError,
    Scheduler,
    Spawner,
    StoppedError,
    TaskDone,
)
from .base import AsyncService, Service
from .errors import SetupError
from .lifecycle import run_async, run_sync, still_runs
from .messages import Call, Op, Record, Reply, key_of, task_name
from .monitor import HealthConfig, start_monitor
from .registry import Registry
from .state import State
from .verdicts import (
    NEVER_STARTED,
    came_up,
    final,
    lost,
    not_ended,
    not_stopped,
    not_up,
    startup_error,
)


class Deadline(NamedTuple):
    """A deadline that has passed: the manager calls *fn*, which checks
    whether it still applies."""

    fn: Callable[[], None]


class Manager:
    """What the manager task runs; built by Services, run by its task."""

    def __init__(
        self, lg: Logger, on: Spawner, inbox: Chan[Any], health: HealthConfig
    ) -> None:
        self._lg = lg
        self._on = on
        self._inbox = inbox
        self._health = health
        self._deadlines: set[asyncio.TimerHandle] = set()  # not passed yet
        self._registry = Registry()
        self._order: dict[Record, None] = {}  # started and live, in start order
        # A shutdown under way: each service's stop timeout, and its reply
        self._closing: tuple[float, Reply] | None = None
        self._target: Record | None = None  # the one a shutdown waits for
        self._ended = False
        # Each Op is done by the method of its name
        self._ops: dict[Op, Callable[..., None]] = {
            op: getattr(self, op.value) for op in Op
        }

    def _act(self, message: Call | TaskDone | Deadline) -> None:
        """Act on one message: a task's end, a deadline, or a call of an op."""
        if isinstance(message, TaskDone):
            self._task_ended(message)
        elif isinstance(message, Deadline):
            message.fn()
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
            while not self._ended:
                self._act(await self._inbox.arecv())
        except Exception as e:
            self._lg.warning("services manager failed", extra={"exception": e})
            raise
        finally:
            self._close()

    def _close(self) -> None:
        """Refuse what was asked and not answered: the manager has ended."""
        for deadline in self._deadlines:  # one passing now would send to a closed inbox
            deadline.cancel()
        self._deadlines.clear()
        self._inbox.close()
        error = NotRunningError("services are closed")
        while True:
            try:
                message = self._inbox.recv(timeout=0)
            except (ChanClosedError, TimeoutError):
                break
            if isinstance(message, Call) and message.reply is not None:
                self._answer(message.reply, error=error)
        for record in self._registry.records():
            for reply in record.replies():
                self._answer(reply, error=error)

    def _after(self, delay: float, fn: Callable[[], None]) -> None:
        """Have *fn* called *delay* seconds on, as a message: on the manager's
        loop, between two others."""

        def passed() -> None:
            self._deadlines.discard(handle)
            self._inbox.send(Deadline(fn))  # unbounded: never waits on the loop

        handle = asyncio.get_running_loop().call_later(delay, passed)
        self._deadlines.add(handle)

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
        with its record."""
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
        self._answer(reply, record)

    def admit(self, parent_key: int, service: Service, reply: Reply) -> None:
        """Take in a child its parent's run spawns; answer with its key."""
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
        # it waits for a dependency, the task asks when to begin: see go()
        record.launched = True
        parent.children.append(record)
        self._answer(reply, record.key)

    def go(self, key: int, reply: Reply) -> None:
        """A child's task asks to begin: answered once its dependencies run."""
        record = self._find(key, reply)
        if record is None:
            return
        record.began = True
        if record.left or record.told:
            self._answer(reply, error=StoppedError(NEVER_STARTED))
        elif self._registry.is_waiting(record):
            record.on_go.append(reply)
        else:
            self._answer(reply)

    def _refuse_go(self, record: Record) -> None:
        """A child stopped while it waits to begin: its task is told, and ends."""
        for reply in record.on_go:
            self._answer(reply, error=StoppedError(NEVER_STARTED))
        record.on_go.clear()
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
        self._order[record] = None

    def _release(self) -> None:
        """Start every waiting service whose dependencies now run."""
        for record in self._registry.released():
            if record.parent is not None:  # its task is there, waiting to begin
                for reply in record.on_go:
                    self._answer(reply)
                record.on_go.clear()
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
        record.state = state
        if state == State.RUNNING:
            for reply in record.on_up:
                self._answer(reply, record.state)
            record.on_up.clear()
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
        """*record* leaves in *state*: every reply due is answered."""
        record.state, record.result, record.error = state, result, error
        record.error_tb = None if error is None else error.__traceback__
        record.left = True
        self._registry.remove(record)
        self._order.pop(record, None)
        self._leave_with(record.children)
        record.children.clear()  # its run is over: nothing asks for them now
        if state == State.FAILED and record.failure is None:
            self._log_failure(record, error)
        for reply in record.on_result:
            self._answer(reply, result, record.raised_error())
        for reply in record.on_left:
            self._answer(reply)
        for reply in record.on_up:
            self._answer_up(reply, record)
        self._refuse_go(record)
        record.replies()
        if record is self._target:
            self._next_stop()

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

    def _find(self, key: int, reply: Reply) -> Record | None:
        """The record of service *key*; None, answered, if nothing holds it now."""
        record = self._registry.held(key)
        if record is None:
            self._answer(reply, error=LookupError(f"no service has key {key} now"))
        return record

    def stop(self, key: int, timeout: float | None, reply: Reply) -> None:
        """Tell the service to stop; answered once it has left, or by *timeout*."""
        record = self._find(key, reply)
        if record is None:
            return
        if record.left:
            self._answer(reply)
            return
        record.on_left.append(reply)
        self._tell(record)
        if timeout is not None:
            overdue = functools.partial(self._stop_overdue, record, timeout, reply)
            self._after(timeout, overdue)

    def _stop_overdue(self, record: Record, timeout: float, reply: Reply) -> None:
        """A stop()'s timeout: unless the service left in time, give up on it,
        then answer: the caller sees it as it was left."""
        if reply not in record.on_left:
            return
        record.on_left.remove(reply)
        self._give_up(record)
        self._answer(reply, error=not_stopped(record, timeout))

    def _give_up(self, record: Record) -> None:
        """*record* did not stop in time: kill its task. One on a loop ends by
        that; one on a thread, which nothing ends, leaves LOST."""
        if record.left:
            return
        if record.task is not None:  # a child's task is its parent's run's
            record.task.kill()
        # Judged by what the service is, not by Task.lost: a Scheduler's job
        # is lost in its worker, and its Task here does not say so
        if not isinstance(record.service, AsyncService):
            self._lose(record)

    def _lose(self, record: Record) -> None:
        """*record* leaves LOST, its thread left to itself; its children with it."""
        for child in list(record.children):
            self._give_up(child)
        self._registry.lose(record)
        self._lg.warning("service lost", extra={"service": record.name})
        self._leave(record, State.LOST, None, lost(record))

    def result(self, key: int, timeout: float | None, reply: Reply) -> None:
        """Answer with the outcome, now or once the service has left."""
        record = self._find(key, reply)
        if record is None:
            return
        if record.left:
            self._answer(reply, record.result, record.raised_error())
            return
        self._await(record.on_result, reply, timeout, not_ended(record))

    def ready(self, key: int, timeout: float | None, reply: Reply) -> None:
        """Answer once the service has come up or left."""
        record = self._find(key, reply)
        if record is None:
            return
        if record.left or record.state == State.RUNNING:
            self._answer_up(reply, record)
            return
        why = functools.partial(not_up, record)
        self._await(record.on_up, reply, timeout, why)

    def look(self, key: int, reply: Reply) -> None:
        """Answer with the service's state."""
        record = self._find(key, reply)
        if record is not None:
            self._answer(reply, record.state)

    def _await(
        self,
        due: list[Reply],
        reply: Reply,
        timeout: float | None,
        why: Callable[[float], Exception],
    ) -> None:
        """Keep *reply* in *due*; if still there at *timeout*, answer it with
        why(timeout)."""
        due.append(reply)
        if timeout is not None:
            judge = functools.partial(why, timeout)  # judged as it expires
            expire = functools.partial(self._expire, due, reply, judge)
            self._after(timeout, expire)

    def _expire(
        self, due: list[Reply], reply: Reply, why: Callable[[], Exception]
    ) -> None:
        """Answer *reply* with why(), unless it was answered already."""
        if reply in due:
            due.remove(reply)
            self._answer(reply, error=why())

    def _answer_up(self, reply: Reply, record: Record) -> None:
        """Answer a ready() wait: the state if the service came up, else why not."""
        if came_up(record):
            self._answer(reply, record.state)
        else:
            self._answer(reply, error=startup_error(record))

    def _tell(self, record: Record) -> None:
        """Ask *record*'s service to stop; one not started yet leaves at once."""
        if record.told:
            return
        record.told = True
        if not record.launched:
            self._leave(record, State.STOPPED, None, StoppedError(NEVER_STARTED))
            return
        record.state = State.STOPPING
        self._refuse_go(record)
        if record.task is not None:  # a child's task is its parent's: stopped there
            record.task.cancel()

    # -- shutdown ----------------------------------------------------------------------

    def shutdown(self, timeout: float, reply: Reply) -> None:
        """Refuse new services, then stop the live ones, last started first,
        *timeout* seconds each; answered once every one has left."""
        if self._closing is not None:
            self._answer(reply, error=RuntimeError("a shutdown is under way"))
            return
        self._closing = (timeout, reply)
        for record in self._registry.waiting():
            self._tell(record)
        self._next_stop()

    def _next_stop(self) -> None:
        """Stop the last started live service that no live service depends on,
        children included; end once there is none."""
        assert self._closing is not None
        timeout, reply = self._closing
        self._target = target = self._last_unneeded()
        if target is None:
            self._ended = True
            self._answer(reply)
            return
        self._tell(target)
        self._after(timeout, functools.partial(self._overdue, target))

    def _last_unneeded(self) -> Record | None:
        """The last started live service no live one depends on: a child that
        does keeps its dependency up until its parent stops. The last started,
        if every one has a dependent; None if none is live."""
        for record in reversed(self._order):
            if not self._registry.has_dependents(record):
                return record
        return next(reversed(self._order), None)

    def _overdue(self, target: Record) -> None:
        """The service a shutdown waits for did not stop in time: go on without it."""
        if target is not self._target:
            return
        self._lg.warning("service did not stop in time", extra={"service": target.name})
        self._give_up(target)  # lost, it has left: the next one's stop has begun
        if not target.left:
            del self._order[target]  # its end, when the kill brings it, makes it leave
            self._next_stop()
