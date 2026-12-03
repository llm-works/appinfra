# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for @uninterrupted: what it accepts, and what it leaves of the
function."""

import functools
import inspect
import weakref
from collections.abc import AsyncIterator

import pytest

from appinfra.runtime import uninterrupted
from appinfra.runtime.core.uninterrupted import is_uninterrupted


async def plain() -> str:
    return "ran"


@uninterrupted
async def marked() -> str:
    return "ran"


class Service:
    @uninterrupted
    async def run(self) -> str:
        return "ran"

    async def other(self) -> str:
        return "ran"


class TestUninterrupted:
    def test_it_returns_the_function_itself(self) -> None:
        """Not a wrapper: a process imports the function by its name, and
        finds the one that was marked."""

        async def fn() -> None: ...

        assert uninterrupted(fn) is fn
        assert inspect.iscoroutinefunction(fn)

    def test_a_marked_function_is_told_apart(self) -> None:
        assert is_uninterrupted(marked)
        assert not is_uninterrupted(plain)

    def test_a_marked_method_is_told_apart_bound(self) -> None:
        service = Service()
        assert is_uninterrupted(service.run)
        assert not is_uninterrupted(service.other)

    def test_a_partial_of_a_marked_function_is_not_marked(self) -> None:
        """The mark is the function's: what wraps it is another callable."""
        assert not is_uninterrupted(functools.partial(marked))

    def test_a_wrapper_of_a_marked_function_is_not_marked(self) -> None:
        """functools.wraps() copies the function's attributes, the mark with
        them: a mark is its own function's, not one that came along."""

        @functools.wraps(marked)
        async def wrapper() -> str:
            return await marked()

        assert not is_uninterrupted(wrapper)
        assert is_uninterrupted(marked)

    def test_an_object_whose_call_is_marked_is_told_apart(self) -> None:
        class Marked:
            @uninterrupted
            async def __call__(self) -> str:
                return "ran"

        class Plain:
            async def __call__(self) -> str:
                return "ran"

        assert is_uninterrupted(Marked())
        assert not is_uninterrupted(Plain())

    def test_an_object_whose_call_is_a_marked_classmethod_is_told_apart(
        self,
    ) -> None:
        """The type's __call__ is then a method bound to the class: the mark
        is read on its function, as for any bound method."""

        class Marked:
            @classmethod
            @uninterrupted
            async def __call__(cls) -> str:
                return "ran"

        assert is_uninterrupted(Marked())

    def test_the_mark_does_not_keep_the_function(self) -> None:
        """The mark names its function without holding it: one made per call
        is freed with its last reference, not by the cycle collector."""

        @uninterrupted
        async def fn() -> None: ...

        gone = weakref.ref(fn)
        del fn
        assert gone() is None

    def test_it_refuses_a_plain_function(self) -> None:
        """Nothing interrupts one: it has only its token already."""

        def fn() -> None: ...

        with pytest.raises(TypeError, match="async function"):
            uninterrupted(fn)  # type: ignore[type-var]

    def test_it_refuses_an_async_generator_function(self) -> None:
        """spawn() refuses one as well: its call gives no result."""

        async def fn() -> AsyncIterator[int]:
            yield 1

        with pytest.raises(TypeError, match="async function"):
            uninterrupted(fn)  # type: ignore[type-var]

    def test_it_refuses_what_is_not_a_function(self) -> None:
        with pytest.raises(TypeError, match="async function"):
            uninterrupted(42)  # type: ignore[type-var]
