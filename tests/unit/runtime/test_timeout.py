# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Timeout policies: what each level down gets, and what a cancel's argument
resolves to."""

from __future__ import annotations

import itertools
import math
import pickle
from decimal import Decimal

import pytest

from appinfra.runtime import FlatTimeout, ReducedTimeout, TimeoutPolicy
from appinfra.runtime.core.cancel.timeout import policy_of
from tests.helpers.reach import a_chain, seconds


def test_flat_gives_every_level_the_same() -> None:
    levels = a_chain(FlatTimeout(2.0, kill_timeout=0.5), 3)
    assert [seconds(ctx) for ctx in levels] == [(2.0, 0.5)] * 3


def test_reduced_gives_each_level_its_share() -> None:
    levels = [seconds(ctx)[0] for ctx in a_chain(ReducedTimeout(10.0), 3)]
    assert levels == pytest.approx([10.0, 7.0, 4.9])
    levels = [seconds(ctx)[0] for ctx in a_chain(ReducedTimeout(10.0, share=0.5), 3)]
    assert levels == pytest.approx([10.0, 5.0, 2.5])


@pytest.mark.parametrize(("timeout", "kill"), [(5.0, 1.0), (5.0, 50.0), (0.2, 3.0)])
def test_a_level_down_is_lost_within_its_owners_share(
    timeout: float, kill: float
) -> None:
    """Its timeout and kill_timeout together are the share of the owner's
    timeout, split as the cancel's are: whatever the two are, at every level."""
    levels = [
        seconds(ctx) for ctx in a_chain(ReducedTimeout(timeout, kill_timeout=kill), 4)
    ]
    assert levels[0] == (timeout, kill)
    for (owners, _), (stop, lost) in itertools.pairwise(levels):
        assert stop + lost == pytest.approx(0.7 * owners)
        assert lost / stop == pytest.approx(kill / timeout)


def test_the_default_split_a_level_down() -> None:
    below = a_chain(ReducedTimeout(5.0, kill_timeout=1.0), 2)[1]
    assert seconds(below) == pytest.approx((35 / 12, 7 / 12))


def test_no_bound_stays_unbounded() -> None:
    for policy in (
        ReducedTimeout(math.inf, kill_timeout=1.0),
        FlatTimeout(math.inf, kill_timeout=1),
    ):
        assert [seconds(ctx) for ctx in a_chain(policy, 3)] == [(math.inf, 1.0)] * 3


def test_a_policys_numbers_are_kept_as_floats() -> None:
    half = Decimal("0.5")
    policy = ReducedTimeout(Decimal(5), half, kill_timeout=1)  # type: ignore[arg-type]
    numbers = (policy.timeout, policy.share, policy.kill_timeout)
    assert numbers == (5.0, 0.5, 1.0)
    assert [type(number) for number in numbers] == [float] * 3


TOO_LARGE = pytest.param(10**400, id="too-large")  # for a float


@pytest.mark.parametrize(
    "kill", [-1.0, math.nan, math.inf, True, TOO_LARGE, Decimal("1e1000")]
)
def test_a_kill_timeout_is_finite_seconds_zero_or_more(kill: float) -> None:
    with pytest.raises(ValueError, match="kill_timeout"):
        FlatTimeout(1.0, kill_timeout=kill)
    with pytest.raises(ValueError, match="kill_timeout"):
        ReducedTimeout(1.0, kill_timeout=kill)


@pytest.mark.parametrize("timeout", [-1.0, math.nan, True, TOO_LARGE])
def test_a_timeout_is_seconds_zero_or_more(timeout: float) -> None:
    with pytest.raises(ValueError, match="0 or more"):
        FlatTimeout(timeout)
    with pytest.raises(ValueError, match="0 or more"):
        ReducedTimeout(timeout)


@pytest.mark.parametrize("share", [0.0, 1.5, -0.1, math.nan, False, Decimal("1e-1000")])
def test_a_share_is_in_zero_to_one(share: float) -> None:
    with pytest.raises(ValueError, match="share"):
        ReducedTimeout(1.0, share=share)


@pytest.mark.parametrize(
    "policy",
    [
        ReducedTimeout(3.0, share=0.4),
        FlatTimeout(2.0),
        ReducedTimeout(math.inf),
        ReducedTimeout(3.0, kill_timeout=0.5),
    ],
)
def test_a_policy_is_plain_data(policy: TimeoutPolicy) -> None:
    """It crosses to another process with a cancel as it is."""
    assert pickle.loads(pickle.dumps(policy)) == policy
    assert isinstance(policy, TimeoutPolicy)


def test_a_cancel_argument_resolves_to_a_policy() -> None:
    default = ReducedTimeout(5.0, kill_timeout=1.0)
    assert policy_of(None, default) is default
    assert policy_of(1.2, default) == ReducedTimeout(1.2, kill_timeout=1.0)
    assert policy_of(math.inf, default) == ReducedTimeout(math.inf, kill_timeout=1.0)
    flat = FlatTimeout(2.0, kill_timeout=0.3)
    assert policy_of(flat, default) is flat  # its own kill_timeout stands
    assert policy_of(FlatTimeout(2.0), default) == FlatTimeout(2.0, kill_timeout=1.0)


def test_an_explicit_reduced_keeps_its_own_share() -> None:
    default = ReducedTimeout(5.0, share=0.5, kill_timeout=1.0)
    assert policy_of(ReducedTimeout(10.0), default) == ReducedTimeout(
        10.0, 0.7, kill_timeout=1.0
    )


def test_seconds_take_the_defaults_share() -> None:
    default = ReducedTimeout(5.0, share=0.5, kill_timeout=1.0)
    assert policy_of(1.2, default) == ReducedTimeout(1.2, share=0.5, kill_timeout=1.0)
    with pytest.raises(ValueError, match="0 or more"):
        policy_of(-1.0, default)
