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


def test_no_bound_stays_unbounded() -> None:
    assert Reduced(math.inf).next().timeout == math.inf
    assert Flat(math.inf).next().timeout == math.inf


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
    "policy", [Reduced(3.0, share=0.4), Flat(2.0), Reduced(math.inf)]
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


def test_a_cancel_argument_resolves_to_a_policy() -> None:
    default = Reduced(5.0)
    assert policy_of(None, default) is default
    assert policy_of(1.2, default) == Reduced(1.2)
    assert policy_of(math.inf, default) == Reduced(math.inf)
    flat = Flat(2.0)
    assert policy_of(flat, default) is flat
