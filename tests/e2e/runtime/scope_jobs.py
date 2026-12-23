# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tasks of the scopes program (scopes.py): importable, as a child process
loads them by name."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, NamedTuple

from appinfra.runtime import Chan, Scope, Target, this_task

# Seconds a step expected now may take: the failure path
DUE = 60.0

# How the tasks of a scope end
CANCEL, KILL, OWNER, JOIN = "cancel", "kill", "owner", "join"


@dataclass(frozen=True)
class Case:
    """One scope: its member runs on *member* and spawns the sibling on
    *sibling*, in a scope of its own if *nested*; the owner is an async
    function if *is_async*, and the scope ends as *ending* says."""

    member: Target
    sibling: Target
    nested: bool
    ending: str
    is_async: bool

    @property
    def stays(self) -> bool:
        """Whether the sibling would end with its member's process, so that
        the member is to outlive it."""
        return self.member is Target.ISOLATED and (
            self.nested or self.sibling is Target.LOCAL
        )


class Chans(NamedTuple):
    """What the tasks of a case tell the program, and are told."""

    said: Chan[str]  # by the sibling
    go: Chan[None]  # the sibling is to end by itself
    up: Chan[None]  # the owner waits for its cancel
    out: Chan[dict[str, Any]]  # what the owner saw


def sibling(case: Case, chans: Chans) -> None:
    """Say it runs, then why it ends: its stop, or told to by itself."""
    chans.said.send("up", timeout=DUE)
    if case.ending == JOIN:
        chans.go.recv(timeout=DUE)
        chans.said.send("done", timeout=DUE)
    elif this_task().stop.wait(DUE):
        chans.said.send("stopped", timeout=DUE)


def member(case: Case, chans: Chans) -> None:
    """Spawn the sibling, and end: after it, if it would end with this."""
    me = this_task()
    scope = Scope(me) if case.nested else None
    call = (sibling, case, chans)
    task = me.spawn(*call, name="sibling", target=case.sibling, scope=scope)
    if case.stays:
        task.join(DUE)


def _names(scope: Scope) -> list[str | None]:
    return [task.name for task in scope.tasks]


def _end(case: Case, chans: Chans, scope: Scope) -> None:
    """End the scope's tasks as the case says, but by the owner's cancel."""
    if case.ending == CANCEL:
        scope.cancel(DUE)
    elif case.ending == KILL:
        scope.kill()
    elif case.ending == JOIN:
        chans.go.send(None, timeout=DUE)


def owner(case: Case, chans: Chans) -> None:
    """Make the scope, and tell what it holds and whether its join() waits,
    with the sibling running and once it is to end."""
    scope = Scope(this_task())
    task = scope.spawn(member, case, chans, name="member", target=case.member)
    if not case.stays:
        task.wait(DUE)
    assert chans.said.recv(timeout=DUE) == "up"
    saw = {"listed": _names(scope), "ended early": scope.join(0)}
    if case.ending == OWNER:
        chans.up.send(None, timeout=DUE)
        this_task().stop.wait(DUE)
    else:
        _end(case, chans, scope)
    saw |= {"joined": scope.join(DUE), "left": _names(scope)}
    chans.out.send(saw, timeout=DUE)


async def async_owner(case: Case, chans: Chans) -> None:
    """owner(), as an async function."""
    scope = Scope(this_task())
    task = scope.spawn(member, case, chans, name="member", target=case.member)
    if not case.stays:
        await task
    assert await chans.said.arecv(timeout=DUE) == "up"
    saw = {"listed": _names(scope), "ended early": await scope.ajoin(0)}
    if case.ending == OWNER:
        try:  # the cancel may come before the send has returned
            await chans.up.asend(None, timeout=DUE)
            await asyncio.sleep(DUE)
        except asyncio.CancelledError:
            pass  # the scope is still to be joined
    else:
        await this_task().call(_end, case, chans, scope)
    saw |= {"joined": await scope.ajoin(DUE), "left": _names(scope)}
    await chans.out.asend(saw, timeout=DUE)


def launch(path: list[Target], case: Case, chans: Chans) -> None:
    """Run the owner at the end of *path*, a task on each of its targets
    spawned by the one before."""
    target, *rest = path
    me = this_task()
    if rest:
        me.spawn(launch, rest, case, chans, target=target).wait(DUE)
        return
    fn = async_owner if case.is_async else owner
    task = me.spawn(fn, case, chans, target=target)
    if case.ending == OWNER:
        chans.up.recv(timeout=DUE)
        task.cancel(DUE)
    if not task.join(DUE):
        raise TimeoutError(f"the owner did not end in {DUE} s")
