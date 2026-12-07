# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A service tree under random interleavings of children failing, the parent
being stopped and the services closing.

Every round checks: every service is torn down once, no child after its
parent; the parent ends stopped, never failed by its children; every actor
ends, and nothing is left behind."""

from __future__ import annotations

import contextlib
import threading
from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import (
    Chan,
    ChanClosedError,
    NotRunningError,
    Runtime,
    StoppedError,
)
from appinfra.service import Handle, Service, Services, State
from tests.helpers.interleave import DUE, Round, rounds

KIDS = 3
# Rounds: raise them for a soak run
ROUNDS = 40


class Kid(Service):
    """Runs until stopped, or fails once told to on *orders*; sends its name
    on *torn* as it is torn down."""

    def __init__(self, name: str, torn: Chan[str]) -> None:
        self._lg = MagicMock()
        self._name, self._torn = name, torn
        self.orders: Chan[str] = Chan(1, process=False)

    @property
    def name(self) -> str:
        return self._name

    def run(self) -> None:
        try:
            order = self.orders.recv()
        except (StoppedError, ChanClosedError):
            return
        raise RuntimeError(order)

    def teardown(self) -> None:
        self._torn.send(self._name)


class Parent(Service):
    """Spawns *kids*, then runs until stopped; sends "parent" on *torn* as it
    is torn down."""

    def __init__(self, kids: list[Kid], torn: Chan[str]) -> None:
        self._lg = MagicMock()
        self._kids, self._torn = kids, torn
        self.spawned = threading.Event()

    @property
    def name(self) -> str:
        return "parent"

    def run(self) -> None:
        for kid in self._kids:
            self.spawn(kid)
        self.spawned.set()
        self.stopping.wait()

    def teardown(self) -> None:
        self._torn.send("parent")


def tree_round(r: Round) -> None:
    """One round: children told to fail at random, while the parent may be
    stopped and the services may close."""
    torn: Chan[str] = Chan(None, process=False)
    kids = [Kid(f"kid-{i}", torn) for i in range(KIDS)]
    parent = Parent(kids, torn)
    with Runtime(MagicMock()) as rt:
        services = Services(MagicMock(), rt, on=rt, stop_timeout=DUE)
        try:
            handle = services.spawn(parent)
            assert parent.spawned.wait(DUE)
            _actors(r, services, handle, kids)
            r.run()
        finally:
            services.close()
    _check(handle, [torn.recv(DUE) for _ in range(KIDS + 1)], torn)


def _actors(r: Round, services: Services, handle: Handle, kids: list[Kid]) -> None:
    """A failer per child, chosen at random to fail or not; a stop of the
    parent and a close of the services, each at random."""
    for kid in kids:

        def fail(kid: Kid = kid) -> None:
            if r.rng.random() < 0.6:
                r.jitter()
                kid.orders.send("told to fail", timeout=0)

        r.actor(fail)

    def stop() -> None:
        r.jitter()
        with contextlib.suppress(NotRunningError):  # closed meanwhile
            handle.stop(DUE)

    if r.rng.random() < 0.5:
        r.actor(stop)
    if r.rng.random() < 0.3:
        r.actor(lambda: (r.jitter(), services.close()))


def _check(handle: Handle, torn: list[str], more: Chan[Any]) -> None:
    """Every service was torn down once, the parent last; the parent ended
    stopped: its children failing does not fail it."""
    assert sorted(torn[:-1]) == [f"kid-{i}" for i in range(KIDS)], torn
    assert torn[-1] == "parent", torn
    with pytest.raises(TimeoutError):
        more.recv(timeout=0)
    assert handle.state == State.STOPPED
    with pytest.raises(StoppedError):
        handle.result(DUE)


class TestTreeInterleaved:
    def test_children_failing_as_the_tree_stops(self) -> None:
        rounds(tree_round, ROUNDS)
