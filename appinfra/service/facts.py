# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The facts of one run of a service, and the state they add up to."""

from __future__ import annotations

from typing import NamedTuple

from ..runtime import Promise
from .state import State, Verdict


class Facts(NamedTuple):
    """What has happened to one run of a service. Each fact is a promise,
    settled one time; nothing else about a run changes, and its state is
    worked out from them (state_of())."""

    key: int
    name: str
    started: Promise[None]
    # With how it runs; or why it did not come up: its check failed, and it is
    # STOPPING, or it left, and how
    healthy: Promise[Verdict]
    stopping: Promise[None]  # it was asked to stop
    over: Promise[Verdict]  # it ended, or was given up on


def new_facts(key: int, name: str) -> Facts:
    """The facts of a run of which nothing has happened yet."""
    return Facts(key, name, Promise(), Promise(), Promise(), Promise())


def state_of(facts: Facts) -> State:
    """The state of the run *facts* are of, in the process they were made in.

    Raises:
        NotRunningError: If the services closed with it still running.
    """
    if facts.over.is_settled():
        return facts.over.wait(0).state
    if facts.stopping.is_settled():
        return State.STOPPING
    if facts.healthy.is_settled():
        return facts.healthy.wait(0).state
    if facts.started.is_settled():
        return State.STARTING
    return State.CREATED
