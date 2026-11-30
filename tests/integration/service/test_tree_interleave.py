# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service tree under random interleavings of children failing, the parent
being stopped and the runtime stopping.

Every round checks: no child leaves the runtime after its parent; the parent
fails at most once, and only with ChildFailedError, naming a child that
failed; every actor ends, and nothing is left behind."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

from appinfra.runtime import Chan, ChanClosedError, StoppedError
from appinfra.service import (
    ChildFailedError,
    RestartPolicy,
    Runner,
    Runtime,
    Service,
    State,
)
from tests.helpers.interleave import DUE, Round, rounds

KIDS = 3
# Rounds: raise them for a soak run
ROUNDS = 40

NO_RESTART = RestartPolicy(restart_on_failure=False)
ENDS = (State.STOPPED, State.FAILED, State.DONE)


class Kid(Service):
    """Runs until stopped, or fails once told to on *orders*."""

    def __init__(self, name: str) -> None:
        self._lg = MagicMock()
        self._name = name
        self.orders: Chan[str] = Chan(1)

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        try:
            order = self.orders.recv()
        except (StoppedError, ChanClosedError):
            return
        raise RuntimeError(order)


class Parent(Service):
    """Spawns *kids*, none restarted, then runs until stopped."""

    def __init__(self, kids: list[Kid]) -> None:
        self._lg = MagicMock()
        self._kids = kids
        self.runners: list[Runner] = []
        self.spawned = threading.Event()

    @property
    def name(self) -> str:
        return "parent"

    def run(self) -> None:
        self.runners.extend(self.spawn(kid, NO_RESTART) for kid in self._kids)
        self.spawned.set()
        self.stopping.wait()


class Ends:
    """The order in which the tree's services reach an end state."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.order: list[tuple[str, State]] = []

    def watch(self, runner: Runner) -> None:
        runner.on_state_change(self._on_change)

    def _on_change(self, name: str, _old: State, new: State) -> None:
        if new in ENDS:
            with self._lock:
                self.order.append((name, new))


def tree_round(r: Round) -> None:
    """One round: children told to fail at random, while the parent may be
    stopped and the runtime may stop."""
    kids = [Kid(f"kid-{i}") for i in range(KIDS)]
    parent = Parent(kids)
    ends = Ends()
    rt = Runtime(MagicMock(), name="tree")  # no isolated service: no logger carried
    rt.start()
    try:
        runner = rt.spawn(parent, NO_RESTART)
        ends.watch(runner)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        for child in parent.runners:
            ends.watch(child)
        _actors(r, rt, runner, kids)
        r.run()
    finally:
        rt.stop(timeout=DUE)
    _check(ends, runner)


def _actors(r: Round, rt: Runtime, runner: Runner, kids: list[Kid]) -> None:
    """A failer per child, chosen at random to fail or not; a stop of the
    parent and a stop of the runtime, each at random."""
    for kid in kids:

        def fail(kid: Kid = kid) -> None:
            if r.rng.random() < 0.6:
                r.jitter()
                kid.orders.send("told to fail", timeout=0)

        r.actor(fail)
    if r.rng.random() < 0.5:
        r.actor(lambda: (r.jitter(), rt.stop_service(runner, timeout=DUE)))
    if r.rng.random() < 0.3:
        r.actor(lambda: (r.jitter(), rt.stop(timeout=DUE)))


def _check(ends: Ends, runner: Runner) -> None:
    """No child ends after its parent; the parent fails at most once, and
    only for a child that failed."""
    names = [name for name, _ in ends.order]
    assert "parent" in names, f"the parent never ended: {ends.order}"
    parent_at = names.index("parent")
    for name in names[parent_at + 1 :]:
        assert name == "parent", f"{name} ended after its parent: {ends.order}"
    failed = [state for name, state in ends.order if name == "parent"]
    assert failed.count(State.FAILED) <= 1, ends.order
    if runner.state == State.FAILED:
        error = runner.exception
        assert isinstance(error, ChildFailedError), repr(error)
        assert (error.child, State.FAILED) in ends.order, ends.order


class TestTreeInterleaved:
    def test_children_failing_as_the_tree_stops(self) -> None:
        rounds(tree_round, ROUNDS)
