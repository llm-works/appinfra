# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""How the manager is asked and told."""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import Any, NamedTuple

from ..runtime import Chan, ChanClosedError, ChanReply, NotRunningError, Promise
from .facts import Facts

# The reply a request carries: answered by the manager, which never waits for it
Reply = ChanReply[Any]


class Op(StrEnum):
    """What the manager can be asked or told: each names the method that does it."""

    # Requests: answered on a reply
    SPAWN = "spawn"
    ADMIT = "admit"
    STOP = "stop"
    GIVE_UP = "give_up"
    LATE = "late"
    LOOK = "look"
    SHUTDOWN = "shutdown"
    # From a service's task: nothing is answered
    CHANGED = "changed"  # a fact was settled: carries nothing, the facts say what
    CHECK_FAILED = "check_failed"
    UNSPAWNED = "unspawned"


class Call(NamedTuple):
    """The manager's *op*, called with *args*: a request it answers on *reply*,
    or with no reply a report from a service's task."""

    op: Op
    args: tuple[Any, ...]
    reply: Reply | None


def ask(inbox: Chan[Any], op: Op, *args: Any) -> Any:
    """Call the manager's *op*; return its answer, or raise the error it
    answered with. NotRunningError once the services are closed. It blocks:
    its caller calls refuse_on_a_loop() first."""
    reply: Reply = ChanReply()
    try:
        inbox.send(Call(op, args, reply))
    except ChanClosedError:  # the inbox's: an answer's own is raised as it is
        raise NotRunningError("services are closed") from None
    return reply.wait()


async def aask(inbox: Chan[Any], op: Op, *args: Any) -> Any:
    """ask(), awaited on an event loop."""
    reply: Reply = ChanReply()
    try:
        await inbox.asend(Call(op, args, reply))
    except ChanClosedError:
        raise NotRunningError("services are closed") from None
    return await reply


def refuse_on_a_loop(call: str) -> None:
    """RuntimeError on an event loop, which *call* would block."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(f"{call} would block the event loop; await a{call}() there")


def tell(inbox: Chan[Any], op: Op, *args: Any) -> None:
    """Report to the manager's *op*; nothing is answered."""
    inbox.send(Call(op, args, None))


async def atell(inbox: Chan[Any], op: Op, *args: Any) -> None:
    """tell(), awaited on an event loop."""
    await inbox.asend(Call(op, args, None))


class Admitted(NamedTuple):
    """A child the manager took in, as the run that spawns it is told: its
    facts, and what its task waits on to begin, if it has to."""

    facts: Facts
    go: Promise[None] | None


def task_name(name: str, key: int) -> str:
    """The name of a service's task: its own, and the key its end is matched by."""
    return f"{name}#{key}"


def key_of(task_name: str | None) -> int | None:
    """The key in a service task's name; None for any other task."""
    _, sep, key = (task_name or "").rpartition("#")
    return int(key) if sep and key.isdigit() else None
