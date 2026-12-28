# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tree of a runtime's tasks: which node holds a scope, when it is let
go, what a walk reaches, and which tasks a refused spawn's cancel is to."""

from __future__ import annotations

import pickle
import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    Config,
    FlatTimeout,
    NotRunningError,
    StoppedError,
    TaskKind,
)
from appinfra.runtime.chan.stop import StopSignal
from appinfra.runtime.core.cancel.node import (
    Branch,
    Found,
    Member,
    Node,
    add,
    find,
    find_joined,
    hold,
    owned,
    release,
    remove,
)
from appinfra.runtime.core.cancel.reach import Reach
from appinfra.runtime.core.cancel.refusal import (
    Cancelled,
    cancel_of,
    is_to_reach,
    with_cancel,
)
from appinfra.runtime.core.cancel.tree import Tree
from tests.helpers.reach import cancel_with


class _T(Member):
    """A task, as the tree needs it."""

    def __init__(self, task_id: int) -> None:
        super().__init__()
        self.id = task_id
        self.name: str | None = str(task_id)
        self.kind = TaskKind.THREAD


class _S(Branch):
    """A scope, as the tree needs it."""

    def __init__(self, owner: _T | None = None, outer: _S | None = None) -> None:
        self._node: Node[_T] = Node(self)
        self.owner, self.outer = owner, outer

    def _owner_task(self) -> _T | None:
        return self.owner

    def _outer(self) -> _S | None:
        return self.outer


def _always(_: Any) -> bool:
    return True


def _never(_: Any) -> bool:
    return False


def _root() -> Node[_T]:
    """The node of a runtime."""
    return Node(None)


def _put(scope: _S, task_id: int) -> _T:
    """A task among *scope*'s."""
    t = _T(task_id)
    scope._node.tasks[task_id] = t
    return t


class _Tells(_S):
    """One that passes a cancel on itself, as one with an on_cancel() does."""

    def _passes_on(self) -> bool:
        return True


@pytest.mark.parametrize("reached", [True, False], ids=["reached", "stop_set"])
def test_a_scope_in_one_that_tells_is_untold_until_its_owner_is_told(
    reached: bool,
) -> None:
    """A join() looks for tasks a cancel missed among those not untold."""
    owner, tree = _T(1), MagicMock(spec=Tree)
    owner.stop = StopSignal()
    scope = _S(owner, _Tells())
    assert Tree.untold(tree, scope)
    if reached:
        owner.cancelled = cancel_with(FlatTimeout(1.0)).context(owner)
    else:
        owner.stop.set()
    assert not Tree.untold(tree, scope)


def _tree() -> Tree:
    """A runtime's, with nothing in it."""
    lg, ending, call_at = MagicMock(), MagicMock(), MagicMock()
    return Tree(lg, threading.Lock(), Config(), ending, call_at, _never)


def test_a_cancel_marks_each_task_before_a_scope_can_refuse_it() -> None:
    """A scope reads its mark without the lock: the owner too, which may wait
    for the task refused, is to know of the cancel by then."""
    t, node, cancel = _T(1), _S()._node, cancel_with(FlatTimeout(1.0))
    t.ended, marked = False, []

    def scopes() -> Iterator[Any]:
        marked.append(t.cancelled is not None)
        yield node, cancel

    found: Any = Found([(t, cancel.context(t))], scopes())  # type: ignore[arg-type]
    assert Tree._mark(_tree(), found) == [t]
    assert marked == [True] and node.cancelled is cancel


def test_a_spawn_refused_for_an_owners_cancel_is_for_what_it_owns() -> None:
    """At any depth, in any of its scopes; not for what is around the owner."""
    owner, beneath, beside = _T(1), _T(2), _T(3)
    around = _S()
    beside.held_by, owner.held_by = around, around
    beneath.held_by = _S(outer=_S(owner, around))
    by_owner = Cancelled(owner, killed=False)
    assert is_to_reach(by_owner, beneath) and not is_to_reach(by_owner, beside)
    beneath.held_by = _S(outer=_Tells(owner, around))
    assert not is_to_reach(by_owner, beneath)


def test_a_refusal_by_another_runtime_is_for_no_task_here() -> None:
    """Nor for one cancelled itself; one by its own is, once it is told."""
    t, own, other = _T(1), _tree(), _tree()
    t.held_by = _Tells()
    own.add(t, None, last=False)
    assert not is_to_reach(Cancelled(own, killed=False), t)
    t.cancelled = cancel_with(FlatTimeout(1.0)).context(t)
    assert is_to_reach(Cancelled(own, killed=False), t)
    assert not is_to_reach(Cancelled(other, killed=False), t)


@pytest.mark.parametrize("error", [StoppedError("why"), NotRunningError("why")])
def test_a_refusal_crosses_to_another_process_without_what_was_cancelled(
    error: Any,
) -> None:
    """That is a scope, a task or a runtime, which do not pickle."""
    of = Cancelled(_tree(), killed=False)
    assert cancel_of(with_cancel(error, of)) is of
    copy = pickle.loads(pickle.dumps(error))
    assert copy.args == ("why",) and cancel_of(copy) is None


def test_a_users_error_may_be_a_refusal_and_any_other_error() -> None:
    bases = (StoppedError, NotRunningError, TimeoutError)
    assert isinstance(type("Expired", bases, {})("why"), bases)


def test_dropping_a_task_leaves_another_of_its_id() -> None:
    """As in the child of an async function: its call, and the task on the
    loop that runs it, which may outlast it."""
    tree = _tree()
    call, running = _T(1), _T(1)
    tree.add(running, None, last=False)
    assert not tree.drop(call) and tree.runs(running)
    assert tree.drop(running) and not tree.runs(running)


def test_a_scope_with_neither_owner_nor_outer_is_held_by_the_root() -> None:
    root, scope = _root(), _S()
    hold(root, scope, _always)
    assert list(root.scopes) == [scope]
    assert scope._node.held_by is root


def test_a_scope_is_held_by_its_owner_while_that_runs() -> None:
    root, owner = _root(), _T(1)
    scope = _S(owner=owner, outer=_S())
    hold(root, scope, _always)
    assert owner.scopes == {scope: None}
    assert scope._node.held_by is owner
    assert not root.scopes  # the outer scope is not reached


def test_a_scope_whose_owner_has_ended_is_held_among_its_outer_scope() -> None:
    root, outer = _root(), _S()
    scope = _S(owner=_T(1), outer=outer)
    hold(root, scope, _never)
    assert list(outer._node.scopes) == [scope]
    assert list(root.scopes) == [outer]  # held in turn


def test_holding_a_scope_twice_holds_it_once() -> None:
    root, scope = _root(), _S()
    hold(root, scope, _always)
    hold(root, scope, _always)
    assert list(root.scopes) == [scope]


def test_an_empty_scope_is_let_go_with_each_scope_it_was_the_last_of() -> None:
    root, outer = _root(), _S()
    inner = _S(outer=outer)
    hold(root, inner, _always)
    release(inner)
    assert not outer._node.scopes and not root.scopes
    assert inner._node.held_by is None and outer._node.held_by is None


def test_a_scope_with_a_task_left_is_kept() -> None:
    root, scope = _root(), _S()
    _put(scope, 1)
    hold(root, scope, _always)
    release(scope)
    assert list(root.scopes) == [scope]


def test_an_outer_scope_with_a_task_left_is_kept() -> None:
    root, outer = _root(), _S()
    inner = _S(outer=outer)
    _put(outer, 1)
    hold(root, inner, _always)
    release(inner)
    assert not outer._node.scopes
    assert list(root.scopes) == [outer]


def test_an_empty_scope_is_let_go_by_the_task_that_owns_it() -> None:
    root, owner = _root(), _T(1)
    scope = _S(owner=owner)
    hold(root, scope, _always)
    release(scope)
    assert owner.scopes is None  # owns none, as before its first
    assert scope._node.held_by is None


def test_a_task_added_through_no_scope_is_the_roots() -> None:
    root, t = _root(), _T(1)
    add(root, t, None, _always)
    assert root.tasks == {1: t}
    remove(root, t, None)
    assert root.empty()


def test_a_task_added_through_a_scope_holds_it_until_removed() -> None:
    root, outer = _root(), _S()
    inner = _S(outer=outer)
    t = _T(1)
    add(root, t, inner, _always)
    assert inner._node.tasks == {1: t}
    assert list(outer._node.scopes) == [inner] and list(root.scopes) == [outer]
    remove(root, t, inner)
    assert root.empty() and outer._node.empty() and inner._node.empty()


def test_an_ended_owner_is_kept_while_its_scopes_hold_tasks() -> None:
    root, owner, held = _root(), _T(1), _T(2)
    add(root, owner, None, _always)
    scope = _S(owner=owner)
    add(root, held, scope, _always)
    remove(root, owner, None)
    assert not root.tasks and root.ended == {1: owner}
    assert owner.held_in is root and scope._node.held_by is owner
    assert root.walk() == [held]  # the holder itself runs no more
    assert owned(owner) == [scope._node]


def test_an_ended_owner_is_let_go_with_the_last_task_of_its_scopes() -> None:
    root, outer, owner, held = _root(), _S(), _T(1), _T(2)
    add(root, owner, outer, _always)
    scope = _S(owner=owner)
    add(root, held, scope, _always)
    remove(root, owner, outer)
    assert list(root.scopes) == [outer]  # kept: it holds the ended owner
    remove(root, held, scope)
    assert owner.held_in is None and owner.scopes is None
    assert root.empty() and outer._node.empty()


def test_a_scope_of_a_kept_owner_is_held_by_it_again() -> None:
    root, owner = _root(), _T(1)
    first, later = _S(owner=owner), _S(owner=owner)
    add(root, owner, None, _always)
    add(root, _T(2), first, _always)
    remove(root, owner, None)
    add(root, _T(3), later, _never)
    assert owner.scopes == {first: None, later: None}


def test_an_owner_that_ended_holding_nothing_is_dropped() -> None:
    root, owner = _root(), _T(1)
    add(root, owner, None, _always)
    remove(root, owner, None)
    assert root.empty() and owner.held_in is None
    scope = _S(owner=owner)
    add(root, _T(2), scope, _never)
    assert list(root.scopes) == [scope]  # as a scope without an owner


def test_a_walk_reaches_every_task_beneath() -> None:
    root = _root()
    top = _T(1)
    root.tasks[1] = top
    owned = _S(owner=top)
    in_owned = _put(owned, 2)
    hold(root, owned, _always)
    nested = _S(outer=_S())
    in_nested = _put(nested, 3)
    hold(root, nested, _always)
    deep = _S(owner=in_owned)
    in_deep = _put(deep, 4)
    hold(root, deep, _always)
    assert set(root.walk()) == {top, in_owned, in_nested, in_deep}
    assert len(root.walk()) == 4


def test_a_walk_of_nothing_is_empty() -> None:
    assert _root().walk() == []
    assert _root().empty()


def test_a_level_is_a_task_a_scope_none() -> None:
    root, a = _root(), _T(1)
    add(root, a, None, _always)
    scope = _S(owner=a)
    nested = _S(outer=scope)
    b, c = _T(2), _T(3)
    add(root, b, scope, _always)
    add(root, c, nested, _always)
    deep = _S(owner=b)
    d = _T(4)
    add(root, d, deep, _always)
    top = cancel_with(FlatTimeout(1.0)).context(a)
    found = find(owned(a), Reach.beneath(top))
    contexts = {t.id: ctx for t, ctx in found.tasks}
    assert {i: ctx.level for i, ctx in contexts.items()} == {2: 1, 3: 1, 4: 2}
    assert contexts[2].owners == (top,) and contexts[4].owners == (contexts[2],)
    assert {node.branch: at.level for node, at in found.nodes} == {
        scope: 1,
        nested: 1,
        deep: 2,
    }


def test_a_cancel_reaches_the_latest_task_first() -> None:
    root = _root()
    for i in (1, 2, 3):
        add(root, _T(i), None, _always)
    found = find([root], cancel_with(FlatTimeout(1.0)))
    assert [t.id for t, _ in found.tasks] == [3, 2, 1]


def test_what_joins_a_found_tree_is_found_by_a_second_look() -> None:
    """A task in a scope found, a scope of a task found, and what is beneath
    either, each at its level; nothing found before."""
    root, a, b = _root(), _T(1), _T(2)
    add(root, a, None, _always)
    scope = _S(owner=a)
    add(root, b, scope, _always)
    found = find([root], cancel_with(FlatTimeout(1.0)))
    assert find_joined(found) == ([], [])
    add(root, _T(3), scope, _always)
    add(root, _T(4), _S(outer=scope), _always)
    owns = _T(5)
    add(root, owns, _S(owner=b), _always)
    add(root, _T(6), _S(owner=owns), _always)
    new = find_joined(found)
    assert {t.id: ctx.level for t, ctx in new.tasks} == {3: 1, 4: 1, 5: 2, 6: 3}
    owners = {t.id: ctx.owners[0].name for t, ctx in new.tasks}
    assert owners == {3: "1", 4: "1", 5: "2", 6: "5"}
    assert find_joined(new) == ([], [])


def test_an_ended_owner_is_a_level_still() -> None:
    root, a, b, c = _root(), _T(1), _T(2), _T(3)
    add(root, a, None, _always)
    scope = _S(owner=a)
    add(root, b, scope, _always)
    deep = _S(owner=b)
    add(root, c, deep, _always)
    remove(root, b, scope)  # b ends; c, in the scope it owns, runs on
    found = find([root], cancel_with(FlatTimeout(1.0)))
    assert [(t.id, ctx.level) for t, ctx in found.tasks] == [(1, 0), (2, 1), (3, 2)]
    assert found.contexts[2].owners == (found.contexts[1],)
