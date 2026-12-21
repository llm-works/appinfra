# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tree of a runtime's tasks: which node holds a scope, when it is let
go, and what a walk reaches."""

from __future__ import annotations

from typing import Any

from appinfra.runtime.core.node import (
    Branch,
    Node,
    add,
    hold,
    release,
    remove,
    take_owned,
)


class _T:
    """A task, as the tree needs it."""

    def __init__(self, task_id: int) -> None:
        self.id = task_id
        self.scopes: dict[Branch, None] | None = None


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


def test_the_scopes_of_a_task_that_ended_are_no_longer_held() -> None:
    root, owner = _root(), _T(1)
    scope = _S(owner=owner)
    hold(root, scope, _always)
    assert take_owned(owner) == [scope]
    assert owner.scopes is None and scope._node.held_by is None
    hold(root, scope, _never)
    assert list(root.scopes) == [scope]


def test_a_task_that_owns_no_scope_leaves_none() -> None:
    assert take_owned(_T(1)) == []


def test_a_task_added_through_no_scope_is_the_roots() -> None:
    root, t = _root(), _T(1)
    add(root, t, object(), _always)
    assert root.tasks == {1: t}
    remove(root, t, object(), _always)
    assert root.empty()


def test_a_task_added_through_a_scope_holds_it_until_removed() -> None:
    root, outer = _root(), _S()
    inner = _S(outer=outer)
    t = _T(1)
    add(root, t, inner, _always)
    assert inner._node.tasks == {1: t}
    assert list(outer._node.scopes) == [inner] and list(root.scopes) == [outer]
    remove(root, t, inner, _always)
    assert root.empty() and outer._node.empty() and inner._node.empty()


def test_removing_an_owner_holds_its_scopes_elsewhere() -> None:
    root, owner, held = _root(), _T(1), _T(2)
    add(root, owner, object(), _always)
    owned = _S(owner=owner)
    add(root, held, owned, _always)
    assert owner.scopes == {owned: None}
    remove(root, owner, object(), _never)
    assert not root.tasks and list(root.scopes) == [owned]
    assert root.walk() == [held]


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
