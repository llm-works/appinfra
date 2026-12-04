# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service tree under random interleavings of children failing, the parent
being stopped and the runtime stopping.

Every round checks: no child leaves the runtime after its parent; the parent
ends once, never failed by its children; every actor ends, and nothing is
left behind."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

from appinfra.runtime import Chan, ChanClosedError, StoppedError
from appinfra.service import Runner, Runtime, Service, State
from tests.helpers.interleave import DUE, Round, rounds

KIDS = 3
# Rounds: raise them for a soak run
ROUNDS = 40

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
        self.runners.extend(self.spawn(kid) for kid in self._kids)
        self.spawned.set()
        self.stopping.wait()


class Ends:
    """The end states the tree's services reach, and whether every child had
    ended when the parent did: read off the runners at the parent's end, as a
    runner is final before its hooks are told."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.order: list[tuple[str, State]] = []
        self.children: list[Runner] = []
        self.children_final_at_parent_end: bool | None = None

    def watch(self, runner: Runner) -> None:
        runner.on_state_change(self._on_change)

    def _on_change(self, name: str, _old: State, new: State) -> None:
        if new not in ENDS:
            return
        with self._lock:
            self.order.append((name, new))
            if name == "parent":
                self.children_final_at_parent_end = not any(
                    child.is_alive() for child in self.children
                )


def tree_round(r: Round) -> None:
    """One round: children told to fail at random, while the parent may be
    stopped and the runtime may stop."""
    kids = [Kid(f"kid-{i}") for i in range(KIDS)]
    parent = Parent(kids)
    ends = Ends()
    rt = Runtime(MagicMock(), name="tree")  # no isolated service: no logger carried
    rt.start()
    try:
        runner = rt.spawn(parent)
        ends.watch(runner)
        rt.ready(runner)
        assert parent.spawned.wait(DUE)
        ends.children = list(parent.runners)
        for child in parent.runners:
            ends.watch(child)
        _actors(r, rt, runner, kids)
        r.run()
    finally:
        rt.shutdown(timeout=DUE)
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
        r.actor(lambda: (r.jitter(), rt.shutdown(timeout=DUE)))


def _check(ends: Ends, runner: Runner) -> None:
    """Every child ends once, and had ended when its parent did; the parent
    ends once, stopped: its children failing does not fail it."""
    names = [name for name, _ in ends.order]
    for child in ends.children:
        assert names.count(child.name) == 1, f"{child.name}: {ends.order}"
    assert ends.children_final_at_parent_end, f"a child outlived it: {ends.order}"
    assert [s for n, s in ends.order if n == "parent"] == [State.STOPPED], ends.order
    assert runner.exception is None, repr(runner.exception)


class TestTreeInterleaved:
    def test_children_failing_as_the_tree_stops(self) -> None:
        rounds(tree_round, ROUNDS)
