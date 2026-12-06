# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""How the manager is asked and told, and what it keeps of each service."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import TracebackType
from typing import Any, NamedTuple

from ..runtime import Chan, ChanClosedError, ChanReply, NotRunningError, Promise, Task
from .base import Service
from .state import State, Verdict

# The reply a request carries: answered by the manager, which never waits for it
Reply = ChanReply[Any]


class Op(StrEnum):
    """What the manager can be asked or told: each names the method that does it."""

    # Requests: answered on a reply
    SPAWN = "spawn"
    ADMIT = "admit"
    GO = "go"
    STOP = "stop"
    LATE = "late"
    LOOK = "look"
    SHUTDOWN = "shutdown"
    # Reports from a service's task: nothing is answered
    MOVED = "moved"
    UNHEALTHY = "unhealthy"
    UNSPAWNED = "unspawned"


class Call(NamedTuple):
    """The manager's *op*, called with *args*: a request it answers on *reply*,
    or with no reply a report from a service's task."""

    op: Op
    args: tuple[Any, ...]
    reply: Reply | None


def ask(inbox: Chan[Any], op: Op, *args: Any) -> Any:
    """Call the manager's *op*; return its answer, or raise the error it
    answered with. NotRunningError once the services are closed."""
    try:
        return inbox.call(lambda reply: Call(op, args, reply))
    except ChanClosedError:
        raise NotRunningError("services are closed") from None


async def aask(inbox: Chan[Any], op: Op, *args: Any) -> Any:
    """ask(), awaited on an event loop."""
    try:
        return await inbox.acall(lambda reply: Call(op, args, reply))
    except ChanClosedError:
        raise NotRunningError("services are closed") from None


def tell(inbox: Chan[Any], op: Op, *args: Any) -> None:
    """Report to the manager's *op*; nothing is answered."""
    inbox.send(Call(op, args, None))


async def atell(inbox: Chan[Any], op: Op, *args: Any) -> None:
    """tell(), awaited on an event loop."""
    await inbox.asend(Call(op, args, None))


@dataclass(eq=False, slots=True, weakref_slot=True)  # one per service: no dict
class Record:
    """A service as the manager keeps it; only the manager writes it."""

    key: int
    service: Service
    name: str
    parent: Record | None = None  # the service whose run spawned it
    depends_on: tuple[str, ...] = ()  # its service's, as it was taken in
    children: list[Record] = field(default_factory=list)  # kept while it lives
    state: State = State.CREATED
    launched: bool = False  # its task was spawned
    began: bool = False  # its task was heard from: it runs, or ran
    task: Task | None = None  # its task, if the manager spawned it
    waiting_on: str | None = None  # the dependency it waits for, if any
    told: bool = False  # asked to stop
    failure: BaseException | None = None  # its health check failed with it
    left: bool = False
    result: Any = None
    error: BaseException | None = None
    # The error's traceback as it left: each raise of it starts from there,
    # where raising the one object again and again would grow it
    error_tb: TracebackType | None = None
    # Settled as it comes up, or as it leaves without having: what every wait
    # for it to be up reads, in any process
    up: Promise[Verdict] = field(default_factory=Promise)
    # Settled as it leaves: what every wait for its end reads
    ended: Promise[Verdict] = field(default_factory=Promise)
    # Replies due once it has left (a stop)
    on_left: list[Reply] = field(default_factory=list)
    # A child's task, waiting to begin: due once its dependencies run
    on_go: list[Reply] = field(default_factory=list)

    def raised_error(self) -> BaseException | None:
        """The error it left with, to raise again: its traceback as it left."""
        return None if self.error is None else self.error.with_traceback(self.error_tb)

    def replies(self) -> list[Reply]:
        """Every reply still due, taken out of the record."""
        waits = (self.on_left, self.on_go)
        due = [reply for wait in waits for reply in wait]
        for wait in waits:  # emptied, not replaced: a deadline holds its list
            wait.clear()
        return due


def task_name(name: str, key: int) -> str:
    """The name of a service's task: its own, and the key its end is matched by."""
    return f"{name}#{key}"


def key_of(task_name: str | None) -> int | None:
    """The key in a service task's name; None for any other task."""
    _, sep, key = (task_name or "").rpartition("#")
    return int(key) if sep and key.isdigit() else None
