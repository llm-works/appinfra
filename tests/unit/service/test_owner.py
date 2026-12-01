# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for the service Runtime's owner task, its handlers driven directly in
an order the inbox can deliver but timing cannot pin down."""

import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from appinfra.runtime import Chan, StopToken, TaskDone
from appinfra.service import RunError, Runner, Runtime, Service, State
from appinfra.service.runtime.owner import (
    GiveUp,
    Owner,
    Ready,
    Spawn,
    StopService,
)
from appinfra.service.runtime.owner.base import _Drain
from appinfra.service.runtime.runner import TEARING
from tests.helpers.service.runner import SimpleService


class Named(Service):
    """A service known by its name and dependencies only."""

    def __init__(self, name: str, *depends: str) -> None:
        self._lg = MagicMock()
        self._name = name
        self._depends = list(depends)

    @property
    def name(self) -> str:
        return self._name

    @property
    def depends_on(self) -> list[str]:
        return self._depends

    def run(self) -> None:
        raise AssertionError("never run by these tests")


def _admit(owner: Owner, service: Service, state: State) -> Runner:
    """Put a runner of *service* in *owner* as spawn() would, in *state*;
    one that does not run waits on its dependencies."""
    runner = Runner(service)
    runner._owner = owner
    runner._state = state  # Private: the owner moves it
    service.stopping = owner._root.child()
    owner._runners[runner.name] = runner
    if state != State.RUNNING:
        owner._deps.wait(service)
    return runner


def test_a_spawn_whose_parent_left_meanwhile_is_refused() -> None:
    """A run's spawn() in flight as its service leaves the runtime, or with
    another service of its name in it now: the child is not admitted."""
    owner = Runtime(MagicMock())._owner
    _admit(owner, SimpleService("parent"), State.RUNNING)
    for parent in (SimpleService("gone"), SimpleService("parent")):
        reply: Chan[Any] = Chan(1)
        kid = Runner(SimpleService("kid"))
        owner._on_spawn(Spawn(kid, False, parent, StopToken(), reply))
        refusal = reply.recv(timeout=0)
        assert isinstance(refusal, RuntimeError)
        assert "is not in runtime" in str(refusal)
    assert "kid" not in owner._runners


def test_a_health_check_outliving_its_run_does_not_pass_the_next_one() -> None:
    """The run ended while its health check blocked in is_healthy(). The
    check's late True belongs to that run: a later start of the service,
    STARTING again, does not run on it."""
    owner = Runtime(MagicMock())._owner
    runner = _admit(owner, SimpleService("slow-check"), State.RUNNING)
    runner._state = State.STARTING  # Private: the owner moves it
    runner._task = MagicMock(id=9)  # its run
    owner._health[runner.name] = 5  # its check, blocked

    owner._on_run(runner, TaskDone(9, "slow-check/run", None, RuntimeError("x")))
    owner._runners[runner.name] = runner  # started again, as a restart does
    runner._state = State.STARTING
    owner._on_health(runner, TaskDone(5, "slow-check/health", True, None))

    assert runner.state == State.STARTING


def test_a_health_result_after_its_run_was_ended_promotes_nothing() -> None:
    """A ready() gave up and ended the run, whose thread has not returned yet;
    the health check reports healthy meanwhile. The run is ending: the start
    is not promoted, and the run's end settles it."""
    owner = Runtime(MagicMock())._owner
    runner = _admit(owner, SimpleService("ending"), State.RUNNING)
    runner._state = State.STARTING  # Private: the owner moves it
    owner._health[runner.name] = 5
    runner.service.stopping.stop()  # as _end_run() leaves it

    owner._on_health(runner, TaskDone(5, "ending/health", True, None))

    assert runner.state == State.STARTING


def test_services_that_leave_without_running_leave_no_token_behind() -> None:
    """A waiter failed as its dependency leaves never reaches a run, which is
    what detaches a token otherwise: leaving does, so the root holds none."""
    owner = Runtime(MagicMock())._owner
    db = _admit(owner, Named("db"), State.RUNNING)
    _admit(owner, Named("api", "db"), State.CREATED)
    db.service.stopping.detach()  # as its run did when it ended

    owner._forget(db)

    assert owner._root._children is None


def test_a_ready_given_up_on_leaves_no_registration() -> None:
    """A ready() on a service still waiting registers its reply channel; once
    the caller gives up, that channel is gone, so repeated waits do not pile
    up."""
    owner = Runtime(MagicMock())._owner
    runner = _admit(owner, Named("api", "db"), State.CREATED)
    waited: Chan[Any] = Chan(1)

    owner._on_ready(Ready(runner, waited))
    assert owner._ready == {runner: [waited]}
    owner._on_give_up(GiveUp(runner, waited, Chan(1)))

    assert owner._ready == {}


def test_a_chain_longer_than_the_recursion_limit_fails_to_its_end() -> None:
    """Each service waits on the one before it; when the first leaves, every
    one fails, however long the chain."""
    owner = Runtime(MagicMock())._owner
    length = sys.getrecursionlimit() * 3
    first = _admit(owner, Named("s0"), State.RUNNING)
    chain = [
        _admit(owner, Named(f"s{i}", f"s{i - 1}"), State.CREATED)
        for i in range(1, length)
    ]

    owner._forget(first)

    assert all(r.state == State.FAILED for r in chain)
    assert owner._runners == {}


def _linked_kid(owner: Owner, state: State) -> tuple[Runner, Runner]:
    """A RUNNING parent and a child of its run in *state*, waiting on a
    missing dependency unless RUNNING."""
    parent = _admit(owner, SimpleService("parent"), State.RUNNING)
    kid = _admit(owner, Named("kid", "missing"), state)
    kid._parent, parent._children = parent, [kid]
    return parent, kid


def _linked_at_reply(parent: Runner, kid: Runner) -> tuple[list[bool], Any]:
    """A stand-in for owner._reply() noting, for each answer, whether *kid*
    was still among *parent*'s children when it went out."""
    seen: list[bool] = []
    return seen, lambda _reply, _value: seen.append(kid in (parent._children or ()))


@pytest.mark.parametrize("left", ["settled", "refused"])
def test_a_stopped_child_is_unlinked_before_its_stop_is_answered(left: str) -> None:
    """The caller of stop_service() reads parent.children once answered: the
    child is gone from it by then, settled or refused while waiting."""
    owner = Runtime(MagicMock())._owner
    state = State.STOPPING if left == "settled" else State.CREATED
    parent, kid = _linked_kid(owner, state)
    owner._stops[kid] = [MagicMock()]
    seen, record = _linked_at_reply(parent, kid)

    # Answered from lifecycle once settled, from base once refused
    with (
        patch("appinfra.service.runtime.owner.lifecycle._reply", side_effect=record),
        patch("appinfra.service.runtime.owner.base._reply", side_effect=record),
    ):
        if left == "settled":
            owner._settle(kid)
        else:
            owner._refuse(kid)

    assert seen == [False]
    assert parent._children == []


def test_a_later_stop_keeps_the_childs_deadline_an_earlier_one_replaces_it(
    fake_clock: Any,
) -> None:
    """The child the drain stops keeps the deadline it has: a second stop
    whose own would end later leaves it, as restarting it would hold the
    siblings and the parent back; one whose would end sooner replaces it.
    Either halts the child again, with the shorter timeout."""
    fake_clock.patch("appinfra.service.runtime.owner.stopping")
    owner = Runtime(MagicMock())._owner
    parent, kid = _linked_kid(owner, State.RUNNING)
    drain = _Drain(MagicMock(), timeout=10.0)
    owner._draining[parent] = drain
    first, second = MagicMock(), MagicMock()

    with (
        patch.object(owner, "_halt") as halt,
        patch.object(owner, "_step", side_effect=[first, second]),
    ):
        owner._drain_halt(parent, drain, kid)  # due in 10 s
        fake_clock.sleep(1.0)
        owner._stop_again(parent, drain, 10.0)  # its own ends in 11 s: later
        assert drain.deadline is first
        first.cancel.assert_not_called()
        owner._stop_again(parent, drain, 0.5)  # in 1.5 s: sooner

    assert drain.deadline is second
    first.cancel.assert_called_once()
    assert [c.args for c in halt.call_args_list] == [
        (kid, 10.0),
        (kid, 10.0),
        (kid, 0.5),
    ]


def test_a_child_given_up_on_by_stop_takes_its_deadline_along() -> None:
    """stop()'s own deadline gives up on the child the drain waits for: the
    next child gets a deadline of its own, the first one's is cancelled."""
    owner = Runtime(MagicMock())._owner
    parent = _admit(owner, SimpleService("parent"), State.RUNNING)
    first, last = (
        _admit(owner, SimpleService(n), State.RUNNING) for n in ("first", "last")
    )
    for kid in (first, last):
        kid._parent = parent
    parent._children = [first, last]
    drain = _Drain(MagicMock(), timeout=5.0)
    owner._draining[parent] = drain
    old, new = MagicMock(), MagicMock()

    with (
        patch.object(owner, "_halt"),
        patch.object(owner, "_step", side_effect=[old, new]),
    ):
        owner._drain_next(parent, drain)  # last started first: "last"
        owner._give_up(last, 5.0)

    old.cancel.assert_called_once()
    assert drain.current is first
    assert drain.deadline is new


def test_more_waiting_children_than_the_recursion_limit_all_leave_first() -> None:
    """A stop of a parent refuses its children one at a time, each waiting
    for a dependency: each leaves within the stop of the one before, and the
    drain goes on to the parent however many there are."""
    owner = Runtime(MagicMock())._owner
    parent = _admit(owner, SimpleService("parent"), State.RUNNING)
    kids = [
        _admit(owner, Named(f"k{i}", "missing"), State.CREATED)
        for i in range(sys.getrecursionlimit() * 3)
    ]
    for kid in kids:
        kid._parent = parent
    parent._children = list(kids)
    reply: Chan[Any] = Chan(2)

    with patch.object(owner, "_end_run") as end_run:
        owner._on_stop_service(StopService(parent, reply, timeout=5.0))

    assert all(k.state == State.FAILED for k in kids)
    assert parent._children == []
    assert list(owner._runners) == ["parent"]
    end_run.assert_called_once_with(parent, 5.0)


def test_a_waiter_reached_twice_as_its_dependencies_leave_fails_once() -> None:
    """a waits on b and c, c on b. When b leaves, c is failed first: that
    fails a, which b's own walk then reaches again. Every waiter fails once,
    and none stays in the runtime."""
    owner = Runtime(MagicMock())._owner
    b = _admit(owner, Named("b"), State.RUNNING)
    c = _admit(owner, Named("c", "b"), State.CREATED)
    a = _admit(owner, Named("a", "b", "c"), State.CREATED)
    drop = owner._deps.drop

    def c_first(name: str) -> list[str]:
        return sorted(drop(name), key=lambda w: w != "c")

    with patch.object(owner._deps, "drop", side_effect=c_first):
        owner._forget(b)

    assert a.state == State.FAILED and c.state == State.FAILED
    assert owner._runners == {}


def test_a_stop_is_answered_first_with_the_budget_of_the_tree_it_stops() -> None:
    """The owner, which alone admits children, tells the caller how long the
    stop it took can take: its children, one at a time, then the service."""
    owner = Runtime(MagicMock())._owner
    parent = _admit(owner, SimpleService("parent"), State.RUNNING)
    kid = _admit(owner, SimpleService("kid"), State.RUNNING)
    kid._parent, parent._children = parent, [kid]
    reply: Chan[Any] = Chan(2)

    with patch.object(owner, "_halt") as halt:
        owner._on_stop_service(StopService(parent, reply, timeout=5.0))

    halt.assert_called_once_with(parent, 5.0)
    assert reply.recv(timeout=0) == 10.0


@pytest.mark.parametrize(
    "state", [State.CREATED, State.FAILED], ids=["start", "restart-attempt"]
)
def test_a_stop_during_the_teardown_of_an_expired_setup_waits_for_it(
    state: State,
) -> None:
    """setup() ended after its ready() expired, and the service is being torn
    down: a stop_service() is answered once the teardown has settled, with the
    service in the runtime until then; a restart attempt is not retried."""
    owner = Runtime(MagicMock())._owner
    runner = _admit(owner, SimpleService("late"), State.RUNNING)
    runner._state = state  # Private: the owner moves it
    if state == State.FAILED:
        owner._restarting.add(runner.name)
    # As _on_setup() leaves an expired setup
    runner._error = RunError(runner.name, "not ready in time")
    runner._teardown = TEARING
    owner._tearing[runner.name] = 11
    reply: Chan[Any] = Chan(2)

    owner._on_stop_service(StopService(runner, reply, timeout=5.0))
    assert reply.recv(timeout=0) == 5.0  # the stop's span
    with pytest.raises(TimeoutError):
        reply.recv(timeout=0)  # not before the teardown settles
    assert owner._runners.get(runner.name) is runner

    with patch.object(owner, "_retry") as retry:
        owner._on_teardown(runner, TaskDone(11, "late/teardown", None, None))

    assert reply.recv(timeout=0) is None
    assert runner.name not in owner._runners
    retry.assert_not_called()


def test_a_halt_racing_a_finished_backoff_ends_the_restart() -> None:
    """A parent's drain halts a child whose backoff had finished, its end
    still queued: the cancel did nothing, and that end must not restart the
    child. It ends STOPPED and leaves, as with stop_service()."""
    owner = Runtime(MagicMock())._owner
    runner = _admit(owner, SimpleService("kid"), State.RUNNING)
    runner._state = State.FAILED  # Private: the owner moves it
    owner._restarting.add(runner.name)
    backoff = owner._backoffs[runner.name] = MagicMock(id=7)

    with patch.object(owner, "_begin") as begin:
        owner._halt(runner, 5.0)
        owner._on_backoff(runner, TaskDone(7, "kid/backoff", None, None))

    backoff.cancel.assert_called_once()
    begin.assert_not_called()
    assert runner.state == State.STOPPED
    assert runner.name not in owner._runners


def test_a_stop_queued_before_a_finished_backoff_ends_the_restart() -> None:
    """The backoff had finished, its end still queued, when the owner handled
    a stop_service(): cancelling it did nothing, and its success must not
    restart the stopped service. The stop is answered instead."""
    owner = Runtime(MagicMock())._owner
    runner = _admit(owner, SimpleService("restarting"), State.RUNNING)
    runner._state = State.FAILED  # Private: the owner moves it
    owner._restarting.add(runner.name)
    backoff = owner._backoffs[runner.name] = MagicMock(id=7)
    reply: Chan[Any] = Chan(2)

    with patch.object(owner, "_begin") as begin:
        owner._on_stop_service(StopService(runner, reply, timeout=5.0))
        owner._on_backoff(runner, TaskDone(7, "restarting/backoff", None, None))

    backoff.cancel.assert_called_once()
    begin.assert_not_called()
    assert reply.recv(timeout=0) == 5.0  # the stop's span
    assert reply.recv(timeout=0) is None
    assert runner.name not in owner._runners


def test_a_childs_result_wait_ends_once_its_parent_lists_it_no_more() -> None:
    """The caller of the child's result() wakes as the wait closes: what it
    reads of the parent then shows the child gone, as a stop's caller does."""
    owner = Runtime(MagicMock())._owner
    parent = _admit(owner, SimpleService("parent"), State.RUNNING)
    child = _admit(owner, SimpleService("kid"), State.RUNNING)
    child._state = State.STOPPED  # Private: the owner moves it
    child._parent = parent
    parent._children = [child]
    listed: list[bool] = []
    left = MagicMock()
    left.close.side_effect = lambda: listed.append(child in parent.children)
    owner._ends[child] = left

    owner._drop(child)

    assert listed == [False]
