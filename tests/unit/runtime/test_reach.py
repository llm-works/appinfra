# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A cancel on its way: the context of each task, the time its policy gives
it, and what is left of it for another process."""

from __future__ import annotations

import dataclasses
import math
import pickle

import pytest

from appinfra.runtime import Flat, Reduced, TaskKind, TimeoutContext, TimeoutPolicy
from appinfra.runtime.core.reach import Reach, give, left, set_heights
from appinfra.testing import FakeClock
from tests.helpers.reach import Named, a_chain, context, seconds


@dataclasses.dataclass(frozen=True)
class Gives(TimeoutPolicy):
    """Gives *total* to every task, and keeps what it was asked with."""

    total: float = 0.0
    asked: list[TimeoutContext] = dataclasses.field(default_factory=list)

    def give(self, ctx: TimeoutContext) -> float:
        self.asked.append(ctx)
        return self.total


@dataclasses.dataclass(frozen=True)
class Fails(TimeoutPolicy):
    """Raises for every task a level down."""

    def give(self, ctx: TimeoutContext) -> float:
        if ctx.owners:
            raise RuntimeError(f"level {ctx.level}")
        return ctx.given


def test_a_context_says_whose_it_is_and_where() -> None:
    policy = Flat(2.0)
    top = Reach.of(policy).context(Named("top", TaskKind.PROCESS))
    below = Reach.beneath(top).context(Named("below", TaskKind.LOOP))
    assert (top.name, top.kind, top.level, top.owners) == (
        "top",
        TaskKind.PROCESS,
        0,
        (),
    )
    assert (below.name, below.kind, below.level) == ("below", TaskKind.LOOP, 1)
    assert below.owners == (top,) and below.policy is policy
    assert below.began == top.began


def test_a_height_counts_the_levels_beneath() -> None:
    top = Reach.of(Flat(1.0)).context(Named())
    short, long = (Reach.beneath(top).context(Named()) for _ in range(2))
    lowest = Reach.beneath(long).context(Named())
    set_heights([top, short, long, lowest])
    assert [ctx.height for ctx in (top, short, long, lowest)] == [3, 1, 2, 1]


def test_what_has_elapsed_is_counted_from_the_cancel() -> None:
    modules = ["appinfra.runtime.core.reach", "appinfra.runtime.timeout"]
    with FakeClock(modules=modules) as clock:
        top = Reach.of(Flat(5.0)).context(Named())
        clock.sleep(2.0)
        assert Reach.beneath(top).context(Named()).elapsed == pytest.approx(2.0)


def test_a_total_is_split_as_the_cancels_own() -> None:
    assert seconds(context(Gives(5.0, kill_timeout=1.0, total=3.0))) == (2.5, 0.5)


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        (Gives(5.0, kill_timeout=1.0, total=math.inf), (math.inf, 1.0)),
        (Gives(math.inf, kill_timeout=1.0, total=4.0), (3.0, 1.0)),
        (Gives(math.inf, kill_timeout=1.0, total=0.5), (0.0, 0.5)),
        (Gives(0.0, kill_timeout=1.0, total=2.0), (0.0, 2.0)),
        (Gives(0.0, kill_timeout=0.0, total=2.0), (2.0, 0.0)),
        (Gives(5.0, kill_timeout=1.0, total=0.0), (0.0, 0.0)),
    ],
    ids=["no-bound", "of-no-bound", "of-no-bound-short", "a-kill", "of-none", "none"],
)
def test_a_total_with_no_proportion_to_keep(
    policy: Gives, expected: tuple[float, float]
) -> None:
    assert seconds(context(policy)) == expected


def test_an_owner_is_asked_first_and_only_once() -> None:
    """One that joins late may come before its owner has its time."""
    policy = Gives(5.0, total=3.0)
    top = Reach.of(policy).context(Named())
    below = Reach.beneath(top).context(Named())
    assert give([below]) is None and give([top]) is None
    assert [ctx is each for ctx, each in zip(policy.asked, (top, below))] == [True] * 2


def test_a_failing_policy_still_gives_time_within_the_owners() -> None:
    policy = Fails(5.0, kill_timeout=1.0)
    top = Reach.of(policy).context(Named())
    below = Reach.beneath(top).context(Named())
    lowest = Reach.beneath(below).context(Named())
    failed = give([top, below, lowest])
    assert str(failed) == "level 1"  # the first of the two
    assert [ctx.total for ctx in (top, below, lowest)] == pytest.approx(
        [6.0, 5.0, 25 / 6]
    )


@pytest.mark.parametrize("answer", [-1.0, math.nan, True, None, "5"])
def test_an_answer_that_is_no_time_is_a_failure(answer: object) -> None:
    ctx = Reach.of(Gives(5.0, total=answer)).context(Named())  # type: ignore[arg-type]
    assert isinstance(give([ctx]), ValueError | TypeError)
    assert ctx.total == 5.0


def test_what_is_left_keeps_the_kill_timeout() -> None:
    ctx = context(Reduced(9.0, kill_timeout=2.0))
    assert seconds(left(ctx, 2.5)) == (2.5, 2.0)
    assert seconds(left(ctx, -1.0)) == (0.0, 2.0)
    assert ctx.total == 11.0 and left(ctx, 2.5).total == 4.5


def test_what_is_left_of_one_not_given_its_time_has_the_policys() -> None:
    """A kill marks its tasks so: only a deadline of now is known."""
    ctx = Reach.of(Flat(0.0, kill_timeout=2.0)).context(Named())
    assert seconds(left(ctx, 0.0)) == (0.0, 2.0)


def test_flat_gives_a_level_down_what_is_left_exactly() -> None:
    """Not split anew: its owner's kill_timeout has not run down."""
    ctx = left(context(Flat(9.0, kill_timeout=2.0)), 3.0)
    below = Reach.beneath(ctx).context(Named())
    assert give([below]) is None
    assert seconds(below) == (3.0, 2.0)


def test_a_context_crosses_with_its_owners() -> None:
    lowest = a_chain(Reduced(5.0, kill_timeout=1.0), 3)[-1]
    crossed = pickle.loads(pickle.dumps(lowest))
    assert crossed == lowest and crossed.owners[0].owners[0].level == 0
