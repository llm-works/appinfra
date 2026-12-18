# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""@sync_lane: an async function placed as sync work by a Scheduler's Policy."""

from __future__ import annotations

import functools

import pytest

from appinfra.runtime import SchedulerLane, SchedulerPolicy, sync_lane


async def _plain_async() -> None:
    """An async function, unmarked."""


@sync_lane
async def _marked() -> None:
    """An async function marked @sync_lane."""


def _sync() -> None:
    """A plain function."""


def test_a_marked_async_function_takes_the_sync_lane() -> None:
    assert SchedulerPolicy().lane(_marked) is SchedulerLane.SYNC


def test_an_unmarked_async_function_takes_the_async_lane() -> None:
    assert SchedulerPolicy().lane(_plain_async) is SchedulerLane.ASYNC


def test_a_plain_function_takes_the_sync_lane() -> None:
    assert SchedulerPolicy().lane(_sync) is SchedulerLane.SYNC


def test_a_callable_made_from_a_marked_function_is_not_marked() -> None:
    made = functools.partial(_marked)
    assert SchedulerPolicy().lane(made) is SchedulerLane.ASYNC


def test_a_plain_function_is_refused() -> None:
    with pytest.raises(TypeError, match="@sync_lane is for an async function"):
        sync_lane(_sync)  # type: ignore[arg-type]
