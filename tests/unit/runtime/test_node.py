# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The tree of a runtime's tasks: which node holds a scope, when it is let
go, and what a walk reaches."""

from __future__ import annotations

from typing import Any

from appinfra.runtime.core.node import Branch, Node, hold, orphaned, release


class _T:
    """A task, as the tree needs it."""

    def __init__(self, task_id: int) -> None:
        self.id = task_id
        self.scopes: dict[Branch, None] | None = None


class _S(Branch):
    """A scope, as the tree needs it."""

    def __init__(self, owner: _T | None = None, outer: _S | None = None) -> None:
        self._node = Node(self)
        self.owner, self.outer = owner, outer

    def _owner_task(self) -> Any:
        return self.owner

    def _outer(self) -> _S | None:
        return self.outer


def _always(_: Any) -> bool:
    return True


def _never(_: Any) -> bool:
    return False


def _put(scope: _S, task_id: int) -> _T:
    """A task among *scope*'s."""
    t = _T(task_id)
    scope._node.tasks[task_id] = t  # type: ignore[assignment]
    return t


def test_a_scope_with_neither_owner_nor_outer_is_held_by_the_root() -> None:
    root, scope = Node(None), _S()
    hold(root, scope, _always)
    assert list(root.scopes) == [scope]
    assert scope._node.held_by is root


def test_a_scope_is_held_by_its_owner_while_that_runs() -> None:
    root, owner = Node(None), _T(1)
    scope = _S(owner=owner, outer=_S())
    hold(root, scope, _always)
    assert owner.scopes == {scope: None}
    assert scope._node.held_by is owner
    assert not root.scopes  # the outer scope is not reached


def test_a_scope_whose_owner_has_ended_is_held_among_its_outer_scope() -> None:
    root, outer = Node(None), _S()
    scope = _S(owner=_T(1), outer=outer)
    hold(root, scope, _never)
    assert list(outer._node.scopes) == [scope]
    assert list(root.scopes) == [outer]  # held in turn


def test_holding_a_scope_twice_holds_it_once() -> None:
    root, scope = Node(None), _S()
    hold(root, scope, _always)
    hold(root, scope, _always)
    assert list(root.scopes) == [scope]


def test_an_empty_scope_is_let_go_with_each_scope_it_was_the_last_of() -> None:
    root, outer = Node(None), _S()
    inner = _S(outer=outer)
    hold(root, inner, _always)
    release(inner)
    assert not outer._node.scopes and not root.scopes
    assert inner._node.held_by is None and outer._node.held_by is None


def test_a_scope_with_a_task_left_is_kept() -> None:
    root, scope = Node(None), _S()
    _put(scope, 1)
    hold(root, scope, _always)
    release(scope)
    assert list(root.scopes) == [scope]


def test_an_outer_scope_with_a_task_left_is_kept() -> None:
    root, outer = Node(None), _S()
    inner = _S(outer=outer)
    _put(outer, 1)
    hold(root, inner, _always)
    release(inner)
    assert not outer._node.scopes
    assert list(root.scopes) == [outer]


def test_an_empty_scope_is_let_go_by_the_task_that_owns_it() -> None:
    root, owner = Node(None), _T(1)
    scope = _S(owner=owner)
    hold(root, scope, _always)
    release(scope)
    assert owner.scopes == {}
    assert scope._node.held_by is None


def test_the_scopes_of_a_task_that_ended_are_no_longer_held() -> None:
    root, owner = Node(None), _T(1)
    scope = _S(owner=owner)
    hold(root, scope, _always)
    assert orphaned(owner) == [scope]  # type: ignore[arg-type]
    assert owner.scopes is None and scope._node.held_by is None
    hold(root, scope, _never)
    assert list(root.scopes) == [scope]


def test_a_task_that_owns_no_scope_leaves_none() -> None:
    assert orphaned(_T(1)) == []  # type: ignore[arg-type]


def test_a_walk_reaches_every_task_beneath() -> None:
    root = Node(None)
    top = _T(1)
    root.tasks[1] = top  # type: ignore[assignment]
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
    assert Node(None).walk() == []
    assert Node(None).empty()
