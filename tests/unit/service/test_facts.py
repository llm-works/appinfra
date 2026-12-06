# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The state a run's facts add up to."""

from __future__ import annotations

import pytest

from appinfra.runtime import NotRunningError
from appinfra.service.facts import Facts, new_facts, state_of
from appinfra.service.state import State, Verdict


def facts_with(*settled: str, over: State | None = None) -> Facts:
    """The facts of a run of which each of *settled* has happened; *over*, it
    is over in that state."""
    facts = new_facts(7, "a")
    if "started" in settled:
        facts.started.settle(None)
    if "healthy" in settled:
        facts.healthy.settle(Verdict(State.RUNNING, None, None))
    if "stopping" in settled:
        facts.stopping.settle(None)
    if over is not None:
        facts.over.settle(Verdict(over, None, None))
    return facts


class TestStateOf:
    @pytest.mark.parametrize(
        ("settled", "state"),
        [
            ((), State.CREATED),
            (("started",), State.STARTING),
            (("started", "healthy"), State.RUNNING),
            (("healthy",), State.RUNNING),
            (("stopping",), State.STOPPING),
            (("started", "stopping"), State.STOPPING),
            (("started", "healthy", "stopping"), State.STOPPING),
        ],
    )
    def test_a_run_not_over_is_as_far_as_its_facts_say(self, settled, state):
        assert state_of(facts_with(*settled)) == state

    @pytest.mark.parametrize(
        "final", [State.DONE, State.FAILED, State.STOPPED, State.ABANDONED]
    )
    @pytest.mark.parametrize(
        "settled", [(), ("started", "healthy"), ("started", "healthy", "stopping")]
    )
    def test_a_run_that_is_over_is_in_its_final_state(self, settled, final):
        """Whatever else happened before."""
        assert state_of(facts_with(*settled, over=final)) == final

    def test_one_that_left_without_coming_up_is_in_the_state_it_left_in(self):
        """Read between the two settles of its leaving: never RUNNING."""
        facts = facts_with("started")
        facts.healthy.settle(Verdict(State.FAILED, None, RuntimeError("setup")))
        assert state_of(facts) == State.FAILED

    def test_facts_failed_as_the_services_closed_raise_that(self):
        facts = facts_with("started", "healthy")
        facts.over.fail(NotRunningError("services are closed"))
        with pytest.raises(NotRunningError):
            state_of(facts)
