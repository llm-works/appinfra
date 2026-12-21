# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tree of a runtime's tasks: the runtime and each scope is a Node, which
holds its tasks and scopes; a task holds the scopes it owns. The runtime's own
stops walk it: shutdown, flush, a failure, and a process task's child told to
stop."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Generic, Protocol, TypeVar


class Member(Protocol):
    """A task, as the tree holds it: its id, and the scopes it owns."""

    id: int
    scopes: dict[Branch, None] | None


M = TypeVar("M", bound=Member)

# Whether a task still runs, as the runtime that holds the tree knows it
Running = Callable[[Member], bool]


class Branch:
    """A scope, as the tree holds it: a Scope is one."""

    _node: Node[Any]

    def _owner_task(self) -> Member | None:
        """The task that owns the scope, if one does and it is still there."""
        raise NotImplementedError

    def _outer(self) -> Branch | None:
        """The scope it is nested in, if any."""
        raise NotImplementedError


class Node(Generic[M]):
    """What a runtime or a scope holds directly: its tasks, by id, and its
    scopes, each while it holds something itself. Plain data: the runtime's
    lock guards it."""

    __slots__ = ("branch", "rt", "tasks", "scopes", "held_by")

    def __init__(self, branch: Branch | None) -> None:
        """The node of the scope *branch*; the runtime's if None."""
        self.branch = branch
        # The runtime whose tree it is in, set by its first spawn: one only
        self.rt: object | None = None
        self.tasks: dict[int, M] = {}
        self.scopes: dict[Branch, None] = {}  # in the order held
        # What holds the scope this is of, while it is held: the node it is
        # in, or the task that owns it
        self.held_by: Node[Any] | Member | None = None

    def empty(self) -> bool:
        """True with neither a task nor a scope."""
        return not self.tasks and not self.scopes

    def walk(self) -> list[M]:
        """Every task beneath, its own first: each before the tasks of the
        scopes it owns."""
        found: list[M] = []
        pending: list[Node[Any]] = [self]
        while pending:
            node = pending.pop()
            for t in node.tasks.values():
                found.append(t)
                if t.scopes:
                    pending.extend(scope._node for scope in t.scopes)
            pending.extend(scope._node for scope in node.scopes)
        return found


def add(root: Node[M], t: M, spawner: object, running: Running) -> None:
    """Put *t* in the tree under *root*: in the Scope *spawner*, which the
    tree then holds, else in *root* itself."""
    if isinstance(spawner, Branch):
        spawner._node.tasks[t.id] = t
        hold(root, spawner, running)
    else:
        root.tasks[t.id] = t


def remove(root: Node[M], t: M, spawner: object, running: Running) -> None:
    """Take *t*, added through *spawner*, out of the tree under *root*: a
    scope it leaves empty is let go, and one it owns that is not is held
    where a scope without a running owner is."""
    if isinstance(spawner, Branch):
        spawner._node.tasks.pop(t.id, None)
        release(spawner)
    else:
        root.tasks.pop(t.id, None)
    for scope in take_owned(t):
        hold(root, scope, running)


def hold(root: Node[Any], scope: Branch, running: Running) -> None:
    """Have the tree under *root* hold *scope*, and each scope it is nested
    in, unless held already: by the task that owns it if *running* says it
    still runs, else in the scope it is nested in, else in *root*."""
    while scope._node.held_by is None:
        owner = scope._owner_task()
        if owner is not None and running(owner):
            if owner.scopes is None:
                owner.scopes = {}
            owner.scopes[scope] = None
            scope._node.held_by = owner
            return
        outer = scope._outer()
        into = root if outer is None else outer._node
        into.scopes[scope] = None
        scope._node.held_by = into
        if outer is None:
            return
        scope = outer


def release(scope: Branch) -> None:
    """Let go of *scope* if it holds nothing, and then of each scope it was
    the last one in."""
    branch: Branch | None = scope
    while branch is not None and branch._node.empty():
        held_by = branch._node.held_by
        if held_by is None:
            return
        branch._node.held_by = None
        if not isinstance(held_by, Node):  # the task that owns it
            if held_by.scopes is not None:
                held_by.scopes.pop(branch, None)
                if not held_by.scopes:
                    held_by.scopes = None  # owns none, as before its first
            return
        held_by.scopes.pop(branch, None)
        branch = held_by.branch


def take_owned(t: Member) -> list[Branch]:
    """Take from *t*, which has ended before them, the scopes it owns that
    still hold something: none of them is held any more."""
    scopes, t.scopes = t.scopes, None
    for scope in scopes or ():
        scope._node.held_by = None
    return list(scopes or ())
