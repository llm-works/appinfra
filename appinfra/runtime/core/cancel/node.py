# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tree of a runtime's tasks: the runtime and each scope is a Node, which
holds its tasks and scopes; a task holds the scopes it owns. Every stop walks
it: a task's cancel or kill reaches the tasks of the scopes it owns, a level
down each, also once the task has ended."""

from __future__ import annotations

import itertools
import math
import time
from collections.abc import Callable, Container, Iterable, Iterator
from typing import Any, ClassVar, Generic, NamedTuple

from typing_extensions import TypeVar

from ..kind import TaskKind
from .reach import Reach, left
from .timeout import TimeoutContext


class Member:
    """A task, as the tree holds it: where it is held, the scopes it owns, and
    the cancels that have reached it. What a task is a subclass of; written
    under the runtime's lock."""

    __slots__ = (
        "held_by",
        "scopes",
        "held_in",
        "cancelled",
        "deadline",
        "deadline_by",
    )

    id: int
    name: str | None
    kind: TaskKind
    ended: bool

    # Whether the runtime of another process kills it and loses it: a kill
    # here only has that one told
    lost_elsewhere: ClassVar[bool] = False

    # The scope that holds it, None for the runtime; the scopes it owns; and
    # the node that keeps it once it has ended while they hold something
    held_by: Branch[Any] | None
    scopes: dict[Branch, None] | None
    held_in: Node[Any] | None
    # The first cancel to reach it, and when it is killed if it still runs, in
    # monotonic seconds; deadline_by, the deadline a cancel gave with that
    # cancel, one value so a reader without the lock sees a matching pair
    cancelled: TimeoutContext | None
    deadline: float
    deadline_by: tuple[float, TimeoutContext] | None

    def __init__(self) -> None:
        """In no tree yet, and reached by no cancel."""
        self.held_by = self.scopes = self.held_in = self.cancelled = None
        self.deadline, self.deadline_by = math.inf, None

    def known_id(self) -> int:
        """The id of its Task: for a Scheduler's job, where it runs, not the
        one it is held by."""
        return self.id

    def cancel_to_send(self) -> TimeoutContext | None:
        """The cancel that reached the task, as cancel() sends it to the
        process that runs it: the one whose deadline the task has, the first
        if none gave one, with the seconds left to it; None if no cancel
        reached it."""
        # Before deadline_by, which Tree._set_deadline() writes first: read
        # None there, this deadline is no cancel's
        deadline = self.deadline
        if (by := self.deadline_by) is not None:
            deadline, ctx = by
        elif (first := self.cancelled) is not None:
            ctx = first  # its deadline inf, or a kill's now
        else:
            return None
        return left(ctx, deadline - time.monotonic())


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
    # Whether its class says when each task is told of a cancel (Scope.on_cancel());
    # in the main process, for one made in a child, also that of one around it there
    _orders: bool = False
    # Whether a task owns it itself, also once that one is gone
    _owned: bool = False

    def _passes_on(self) -> bool:
        """Whether a cancel stops here now, for _pass_on(); a kill does not."""
        return False

    def _pass_on(self, cancel: Reach) -> None:
        """Take *cancel* on to the tasks, as it is at them: off the runtime's
        lock, each once the scope says so."""
        raise NotImplementedError

    def _told_there(self) -> bool:
        """Whether another process, where it was made, has the cancel that came
        and passes it on."""
        return False

    def _spawn_on(self, on: Any, call: tuple[Any, ...]) -> H:
        """Have *on* spawn *call*, _spawn_for()'s arguments past its binding,
        and hold the task, which spawns through the scope."""
        raise NotImplementedError

    def _made_by(self, owner: Any) -> Branch[Any]:
        """The scope that *owner*, one of its tasks, made in another process,
        as this one holds it; the scope itself if *owner* owns that, or the
        nearest around it a task owns."""
        raise NotImplementedError

    def _hold_spawned(self, admit: Callable[[], Any]) -> None:
        """Hold the task *admit* gives, one spawned elsewhere, as the object it
        is, not made one of the scope's task_type here: never refused as too
        late, but cancelled. Never waits."""
        raise NotImplementedError

    def _watchers(self) -> Iterable[Any]:
        """What watches the tasks that made the scope and those around it,
        which may wait for its tasks: a TaskWatcher each."""
        raise NotImplementedError

    def _owner_task(self) -> Member | None:
        """The task that owns the scope, if one does and it is still there."""
        raise NotImplementedError

    def _outer(self) -> Branch | None:
        """The scope it is nested in, if any."""
        raise NotImplementedError

    def _nearest_owned(self) -> Branch[Any]:
        """The scope itself if a task owns it, else the nearest around it that
        one owns; the outermost if none does."""
        scope: Branch[Any] = self
        while not scope._owned and (outer := scope._outer()) is not None:
            scope = outer
        return scope

    def _cancelled_with(self) -> Reach | None:
        """The first cancel to reach the scope, as its tasks get it: through
        the tree, or through its owner while it holds no task; None if none."""
        if self._node.cancelled is not None:
            return self._node.cancelled
        return self._owners_cancel()

    def _owners_cancel(self) -> Reach | None:
        """The owner's cancel, as the scope's tasks get it; None if none came."""
        owner = self._owner_task()
        if owner is None or owner.cancelled is None:
            return None
        return Reach.beneath(owner.cancelled)


class Node(Generic[M]):
    """What a runtime or a scope holds directly: its tasks, by id, and its
    scopes, each while it holds something itself. Plain data: the runtime's
    lock guards it."""

    __slots__ = ("branch", "tree", "tasks", "ended", "scopes", "held_by", "cancelled")

    def __init__(self, branch: Branch | None) -> None:
        """The node of the scope *branch*; the runtime's if None."""
        self.branch = branch
        # The Tree (tree.py) it is in, one only: set as the scope is made, or
        # for one made in a child, by its first spawn
        self.tree: object | None = None
        self.tasks: dict[int, M] = {}
        # Its tasks that have ended while scopes they own hold something:
        # kept, so that a cancel of one still reaches what it owns
        self.ended: dict[int, M] = {}
        self.scopes: dict[Branch, None] = {}  # in the order held
        # What holds the scope this is of, while it is held: the node it is
        # in, or the task that owns it
        self.held_by: Node[Any] | Member | None = None
        # The first cancel to reach the scope, as it did: what one of its
        # tasks that joins later is cancelled with
        self.cancelled: Reach | None = None

    def empty(self) -> bool:
        """True with no task, ended or not, and no scope."""
        return not self.tasks and not self.ended and not self.scopes

    def walk(self) -> list[M]:
        """Every task beneath still running: each before the tasks of the
        scopes it owns."""
        found: list[M] = []
        pending: list[Node[M]] = [self]
        while pending:
            node = pending.pop()
            for t in node.tasks.values():
                found.append(t)
                if t.scopes:
                    pending.extend(owned(t))
            for t in node.ended.values():
                pending.extend(owned(t))
            pending.extend(s._node for s in node.scopes)
        return found


def was_reached(t: Member) -> bool:
    """True once a cancel or kill has reached *t*, its stop set or about to be."""
    return t.cancelled is not None


def add(root: Node[M], t: M, scope: Branch | None, running: Running) -> None:
    """Put *t* in the tree under *root*: in *scope*, which the tree then
    holds, or if None in *root* itself."""
    if scope is not None:
        scope._node.tasks[t.id] = t
        hold(root, scope, running)
    else:
        root.tasks[t.id] = t


def remove(root: Node[M], t: M, scope: Branch | None) -> None:
    """Take *t*, added in *scope* and ended, out of the tree under *root*; a
    scope it leaves empty is let go. One that owns scopes still holding
    something is kept as their holder (Node.ended) until they empty."""
    node = root if scope is None else scope._node
    node.tasks.pop(t.id, None)
    if t.scopes:
        node.ended[t.id] = t
        t.held_in = node
    elif scope is not None:
        release(scope)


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


class Found(NamedTuple, Generic[M]):
    """What a cancel reaches, as found: every task with its context, one that has ended
    but still holds a scope included, each owner before what it owns; and
    every node, with the cancel there."""

    tasks: list[tuple[M, TimeoutContext]]
    nodes: list[tuple[Node[M], Reach]]

    @property
    def contexts(self) -> list[TimeoutContext]:
        """The tasks' contexts, in their order."""
        return [ctx for _, ctx in self.tasks]


# The scopes a cancel stopped at, as each passes it on (Branch._passes_on()),
# with the cancel there; None for a kill, which enters them
Passing = dict[Branch[Any], Reach]


def find(
    nodes: Iterable[Node[M]], cancel: Reach, passing: Passing | None = None
) -> Found[M]:
    """What *cancel* reaches beneath *nodes*, whose own tasks it is at: a level
    down under each task that owns the scope they are in, as a scope is no
    level of its own. A node's tasks latest first. What passes it on is added
    to *passing*."""
    return _walk([(node, cancel) for node in nodes], passing)


def find_from(t: M, ctx: TimeoutContext, passing: Passing | None = None) -> Found[M]:
    """What the cancel that reaches *t* as *ctx* does: *t* itself, first, and
    what is beneath the scopes it owns; *passing* as for find()."""
    beneath = _into(t.scopes or (), Reach.beneath(ctx), passing)
    found: Found[M] = _walk(list(beneath), passing)
    found.tasks.insert(0, (t, ctx))
    return found


def find_joined(found: Found[M], passing: Passing | None = None) -> Found[M]:
    """What has joined since *found* was: the tasks and scopes now held by its
    nodes and tasks, and what is beneath them; *passing* as for find()."""
    tasks = {t.id for t, _ in found.tasks}
    nodes = {node for node, _ in found.nodes}
    nodes.update(scope._node for scope in passing or ())  # stopped at: not new
    pending: list[tuple[Node[M], Reach]] = []
    for node, at in found.nodes:
        new: Node[M] = Node(None)
        new.tasks = {i: t for i, t in node.tasks.items() if i not in tasks}
        new.ended = {i: t for i, t in node.ended.items() if i not in tasks}
        new.scopes = {s: None for s in node.scopes if s._node not in nodes}
        if not new.empty():
            pending.append((new, at))
    for t, ctx in found.tasks:
        if t.scopes:
            joined = [s for s in t.scopes if s._node not in nodes]
            pending.extend(_into(joined, Reach.beneath(ctx), passing))
    return _walk(pending, passing)


def _into(
    scopes: Iterable[Branch[Any]], at: Reach, passing: Passing | None
) -> Iterator[tuple[Node[Any], Reach]]:
    """The nodes of *scopes* that a walk with the cancel *at* enters; a scope
    that passes it on goes to *passing* instead, unless that is None."""
    for scope in scopes:
        if passing is not None and scope._passes_on():
            passing.setdefault(scope, at)
        else:
            yield scope._node, at


def _walk(pending: list[tuple[Node[M], Reach]], passing: Passing | None) -> Found[M]:
    """What is beneath the nodes *pending*, the cancel at each one's own
    tasks with it; *passing* as for find()."""
    found: Found[M] = Found([], [])
    while pending:
        node, at = pending.pop()
        found.nodes.append((node, at))
        # Latest first: a Pool launches its pending tasks in spawn order, and
        # each is cancelled before a running one frees its slot
        for t in itertools.chain(reversed(node.tasks.values()), node.ended.values()):
            ctx = at.context(t)
            found.tasks.append((t, ctx))
            if t.scopes:
                pending.extend(_into(t.scopes, Reach.beneath(ctx), passing))
        pending.extend(_into(node.scopes, at, passing))
    return found


def without(node: Node[M], ids: Container[int]) -> Node[M]:
    """A view of *node* without its running tasks of *ids*, for a walk that
    reaches those apart: the same scopes and ended tasks; under the lock."""
    view: Node[M] = Node(None)
    # Nor a job that runs here, where its Scope was made: held by an id of its
    # own, next to the handle, which is told and has it stopped
    view.tasks = {
        i: t for i, t in node.tasks.items() if i not in ids and t.known_id() not in ids
    }
    view.ended, view.scopes = node.ended, node.scopes
    return view


def owned(t: Member) -> list[Node[Any]]:
    """The nodes of the scopes *t* owns."""
    return [scope._node for scope in t.scopes or ()]
