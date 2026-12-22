# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tree of a runtime's tasks: the runtime and each scope is a Node, which
holds its tasks and scopes; a task holds the scopes it owns. Every stop walks
it: a task's cancel or kill reaches the tasks of the scopes it owns, a level
down each, also once the task has ended."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Generic, Protocol

from typing_extensions import TypeVar

from ..timeout import TimeoutPolicy


class Member(Protocol):
    """A task, as the tree holds it: its id, the scopes it owns, and the node
    that keeps it once it has ended while they hold something."""

    id: int
    scopes: dict[Branch, None] | None
    held_in: Node[Any] | None


M = TypeVar("M", bound=Member)

# The class of the handles a scope makes: a Task's
H = TypeVar("H", default=Any)

# Whether a task still runs, as the runtime that holds the tree knows it
Running = Callable[[Member], bool]


class Branch(Generic[H]):
    """A scope of tasks of class *H*, as the tree and a spawn take it: a Scope
    is one."""

    _node: Node[Any]
    # The runtime of its owner, which its tasks' own spawns go through
    _on: Any

    def _spawn_on(
        self, on: Any, call: tuple[Any, ...], holder: object | None = None
    ) -> H:
        """Have *on* spawn *call*, _spawn_for()'s arguments past its spawner,
        and hold the task. What it spawns through is the scope, or *holder*."""
        raise NotImplementedError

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

    __slots__ = ("branch", "rt", "tasks", "ended", "scopes", "held_by", "cancelled")

    def __init__(self, branch: Branch | None) -> None:
        """The node of the scope *branch*; the runtime's if None."""
        self.branch = branch
        # The runtime whose tree it is in, set by its first spawn: one only
        self.rt: object | None = None
        self.tasks: dict[int, M] = {}
        # Its tasks that have ended while scopes they own hold something:
        # kept, so that a cancel of one still reaches what it owns
        self.ended: dict[int, M] = {}
        self.scopes: dict[Branch, None] = {}  # in the order held
        # What holds the scope this is of, while it is held: the node it is
        # in, or the task that owns it
        self.held_by: Node[Any] | Member | None = None
        # Once a cancel has reached the scope: what its tasks were cancelled
        # with, and what one that joins later is
        self.cancelled: TimeoutPolicy | None = None

    def empty(self) -> bool:
        """True with no task, ended or not, and no scope."""
        return not self.tasks and not self.ended and not self.scopes

    def walk(self) -> list[M]:
        """Every task beneath still running: each before the tasks of the
        scopes it owns."""
        return [t for t, _ in levels([self], 0, latest_first=False)[0]]


def add(root: Node[M], t: M, spawner: object, running: Running) -> None:
    """Put *t* in the tree under *root*: in the Scope *spawner*, which the
    tree then holds, else in *root* itself."""
    if isinstance(spawner, Branch):
        spawner._node.tasks[t.id] = t
        hold(root, spawner, running)
    else:
        root.tasks[t.id] = t


def remove(root: Node[M], t: M, spawner: object) -> None:
    """Take *t*, added through *spawner* and ended, out of the tree under
    *root*; a scope it leaves empty is let go. One that owns scopes still
    holding something is kept as their holder (Node.ended) until they empty."""
    node = spawner._node if isinstance(spawner, Branch) else root
    node.tasks.pop(t.id, None)
    if t.scopes:
        node.ended[t.id] = t
        t.held_in = node
    elif isinstance(spawner, Branch):
        release(spawner)


def hold(root: Node[Any], scope: Branch, running: Running) -> None:
    """Have the tree under *root* hold *scope*, and each scope it is nested
    in, unless held already: by the task that owns it if it is in the tree,
    running or kept as a holder, else in the scope it is nested in, else in
    *root*."""
    while scope._node.held_by is None:
        owner = scope._owner_task()
        if owner is not None and (owner.held_in is not None or running(owner)):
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
    """Let go of *scope* if it holds nothing, and then of what held it once
    that holds nothing either: the scope it was in, or an ended task that
    owned it."""
    branch: Branch | None = scope
    while branch is not None and branch._node.empty():
        held_by = branch._node.held_by
        if held_by is None:
            return
        branch._node.held_by = None
        if isinstance(held_by, Node):
            held_by.scopes.pop(branch, None)
            branch = held_by.branch
            continue
        if held_by.scopes is not None:  # the task that owns it
            held_by.scopes.pop(branch, None)
            if not held_by.scopes:
                held_by.scopes = None  # owns none, as before its first
        branch = _let_go_ended(held_by)


def _let_go_ended(t: Member) -> Branch | None:
    """Drop *t* from the node that keeps it, ended, once it owns no scope;
    returns that node's scope, to let go of in turn. None otherwise."""
    node = t.held_in
    if node is None or t.scopes:
        return None
    node.ended.pop(t.id, None)
    t.held_in = None
    return node.branch


def levels(
    nodes: Iterable[Node[M]], level: int, *, latest_first: bool = True
) -> tuple[list[tuple[M, int]], list[tuple[Node[M], int]]]:
    """Every task still running beneath *nodes*, at *level*, with its level:
    one more under each task that owns the scope it is in, as a scope is no
    level of its own; and every scope's node beneath, *nodes* included, with
    the level of its tasks. A node's tasks latest first, for a cancel, unless
    not *latest_first*."""
    found: list[tuple[M, int]] = []
    scopes: list[tuple[Node[M], int]] = []
    pending = [(node, level) for node in nodes]
    while pending:
        node, at = pending.pop()
        if node.branch is not None:
            scopes.append((node, at))
        # Latest first: a Pool launches its pending tasks in spawn order, and
        # each is cancelled before a running one frees its slot
        tasks = node.tasks.values()
        for t in reversed(tasks) if latest_first else tasks:
            found.append((t, at))
            pending.extend((s._node, at + 1) for s in t.scopes or ())
        for t in node.ended.values():
            pending.extend((s._node, at + 1) for s in t.scopes or ())
        pending.extend((s._node, at) for s in node.scopes)
    return found, scopes


def without(node: Node[M], t: M | None) -> Node[M]:
    """A view of the runtime's *node* without its task *t*, for a walk that
    reaches *t* apart: the same scopes and ended tasks; under the lock."""
    view: Node[M] = Node(None)
    view.tasks = {i: each for i, each in node.tasks.items() if each is not t}
    view.ended, view.scopes = node.ended, node.scopes
    return view


def owned(t: Member) -> list[Node[Any]]:
    """The nodes of the scopes *t* owns."""
    return [scope._node for scope in t.scopes or ()]
