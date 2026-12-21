# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tree of a runtime's tasks: the runtime and each scope is a Node, which
holds its tasks and scopes; a task holds the scopes it owns. Every stop walks
it."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # A cycle: a task holds the scopes it owns
    from .task import _Task


class Branch:
    """A scope, as the tree holds it: a Scope is one."""

    _node: Node

    def _owner_task(self) -> _Task | None:
        """The task that owns the scope, if one does and it is still there."""
        raise NotImplementedError

    def _outer(self) -> Branch | None:
        """The scope it is nested in, if any."""
        raise NotImplementedError


class Node:
    """What a runtime or a scope holds directly: its tasks, by id, and its
    scopes, each while it holds something itself. Plain data: the runtime's
    lock guards it."""

    __slots__ = ("of", "tasks", "scopes", "held_by")

    def __init__(self, of: Branch | None) -> None:
        """The node of the scope *of*; the runtime's if None."""
        self.of = of
        self.tasks: dict[int, _Task] = {}
        self.scopes: dict[Branch, None] = {}  # in the order held
        # What holds the scope this is of, while it is held: the node it is
        # in, or the task that owns it
        self.held_by: Node | _Task | None = None

    def empty(self) -> bool:
        """True with neither a task nor a scope."""
        return not self.tasks and not self.scopes

    def walk(self) -> list[_Task]:
        """Every task beneath, its own first: each before the tasks of the
        scopes it owns."""
        found: list[_Task] = []
        pending = [self]
        while pending:
            node = pending.pop()
            for t in node.tasks.values():
                found.append(t)
                if t.scopes:
                    pending.extend(scope._node for scope in t.scopes)
            pending.extend(scope._node for scope in node.scopes)
        return found


def hold(root: Node, scope: Branch, running: Callable[[_Task], bool]) -> None:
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
            return
        held_by.scopes.pop(branch, None)
        branch = held_by.of


def orphaned(t: _Task) -> list[Branch]:
    """The scopes *t* owns that still hold something, no longer held by it:
    *t* has ended before them."""
    scopes, t.scopes = t.scopes, None
    for scope in scopes or ():
        scope._node.held_by = None
    return list(scopes or ())
