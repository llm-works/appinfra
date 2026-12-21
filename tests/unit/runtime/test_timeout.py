# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Timeout policies: what each level down gets, and what a cancel's argument
resolves to."""

from __future__ import annotations

import math
import pickle

import pytest

from appinfra.runtime import Flat, Reduced, TimeoutPolicy
from appinfra.runtime.timeout import policy_of


def test_flat_gives_every_level_the_same() -> None:
    policy = Flat(1.2)
    assert policy.next() is policy and policy.next().next().timeout == 1.2


def test_reduced_gives_each_level_its_share() -> None:
    levels = [Reduced(10.0)]
    for _ in range(2):
        levels.append(levels[-1].next())
    assert [p.timeout for p in levels] == pytest.approx([10.0, 7.0, 4.9])
    assert Reduced(10.0, share=0.5).next() == Reduced(5.0, share=0.5)


@pytest.mark.parametrize(("timeout", "kill"), [(5.0, 1.0), (5.0, 50.0), (0.2, 3.0)])
def test_a_level_down_is_lost_within_its_owners_share(
    timeout: float, kill: float
) -> None:
    """Its timeout and kill_timeout together are the share of the owner's
    timeout, split as the owner's are: whatever the two are, at every level."""
    owner = Reduced(timeout, kill_timeout=kill)
    for _ in range(3):
        below = owner.next()
        assert below.kill_timeout is not None and owner.kill_timeout is not None
        assert below.timeout + below.kill_timeout == pytest.approx(0.7 * owner.timeout)
        assert below.kill_timeout / below.timeout == pytest.approx(kill / timeout)
        owner = below


def test_the_default_split_a_level_down() -> None:
    below = Reduced(5.0, kill_timeout=1.0).next()
    assert (below.timeout, below.kill_timeout) == pytest.approx((35 / 12, 7 / 12))


def test_with_no_kill_timeout_the_timeout_alone_is_reduced() -> None:
    assert Reduced(10.0).next() == Reduced(7.0)
    assert Reduced(10.0, kill_timeout=0.0).next() == Reduced(7.0, kill_timeout=0.0)


def test_flat_keeps_its_kill_timeout_at_every_level() -> None:
    assert Flat(2.0, kill_timeout=0.5).next() == Flat(2.0, kill_timeout=0.5)


def test_no_bound_stays_unbounded() -> None:
    assert Reduced(math.inf).next().timeout == math.inf
    assert Flat(math.inf).next().timeout == math.inf
    unbounded = Reduced(math.inf, kill_timeout=1.0)
    assert unbounded.next() == unbounded


@pytest.mark.parametrize("kill", [-1.0, math.nan, math.inf, True])
def test_a_kill_timeout_is_finite_seconds_zero_or_more(kill: float) -> None:
    with pytest.raises(ValueError, match="kill_timeout"):
        Flat(1.0, kill_timeout=kill)
    with pytest.raises(ValueError, match="kill_timeout"):
        Reduced(1.0, kill_timeout=kill)


@pytest.mark.parametrize("timeout", [-1.0, math.nan, True])
def test_a_timeout_is_seconds_zero_or_more(timeout: float) -> None:
    with pytest.raises(ValueError, match="0 or more"):
        Flat(timeout)
    with pytest.raises(ValueError, match="0 or more"):
        Reduced(timeout)


@pytest.mark.parametrize("share", [0.0, 1.5, -0.1, math.nan, False])
def test_a_share_is_in_zero_to_one(share: float) -> None:
    with pytest.raises(ValueError, match="share"):
        Reduced(1.0, share=share)


@pytest.mark.parametrize(
    "policy",
    [
        Reduced(3.0, share=0.4),
        Flat(2.0),
        Reduced(math.inf),
        Reduced(3.0, kill_timeout=0.5),
    ],
)
def test_a_policy_is_plain_data(policy: TimeoutPolicy) -> None:
    """It crosses to another process with a cancel as it is."""
    assert pickle.loads(pickle.dumps(policy)) == policy
    assert isinstance(policy, TimeoutPolicy)


def test_what_is_left_of_a_policy_keeps_its_kind_and_fields() -> None:
    """As a cancel sends it to another process: the seconds left, none below
    0 once its deadline has passed."""
    assert Reduced(9.0, share=0.4).left(2.5) == Reduced(2.5, share=0.4)
    assert Flat(9.0).left(-1.0) == Flat(0.0)
    # The kill_timeout as it is: only the timeout has run down
    left = Reduced(9.0, kill_timeout=2.0).left(2.5)
    assert left == Reduced(2.5, kill_timeout=2.0)


def test_a_cancel_argument_resolves_to_a_policy() -> None:
    default = Reduced(5.0, kill_timeout=1.0)
    assert policy_of(None, default) is default
    assert policy_of(1.2, default) == Reduced(1.2, kill_timeout=1.0)
    assert policy_of(math.inf, default) == Reduced(math.inf, kill_timeout=1.0)
    flat = Flat(2.0, kill_timeout=0.3)
    assert policy_of(flat, default) is flat  # its own kill_timeout stands
    assert policy_of(Flat(2.0), default) == Flat(2.0, kill_timeout=1.0)


def test_an_explicit_reduced_keeps_its_own_share() -> None:
    default = Reduced(5.0, share=0.5, kill_timeout=1.0)
    assert policy_of(Reduced(10.0), default) == Reduced(10.0, 0.7, kill_timeout=1.0)


def test_seconds_take_the_defaults_share() -> None:
    default = Reduced(5.0, share=0.5, kill_timeout=1.0)
    assert policy_of(1.2, default) == Reduced(1.2, share=0.5, kill_timeout=1.0)
    with pytest.raises(ValueError, match="0 or more"):
        policy_of(-1.0, default)
