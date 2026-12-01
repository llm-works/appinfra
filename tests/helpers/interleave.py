# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Random interleavings of concurrent actors, checked round by round.

A scenario sets up one round: the objects under test, and its actors, the
calls that run concurrently on threads of their own. ``round.run()`` releases
them together and joins them; the scenario then checks its invariants. Each
round varies the order of operations through ``round.jitter()``, which yields
the CPU a random number of times: no timed sleeps.

A failure names the seed of its rounds: ``rounds(..., seed=S)`` replays the
same random choices. The scheduler's interleaving still varies from one run
to the next, so a replay makes a failure likely again, not certain.
"""

from __future__ import annotations

import multiprocessing as mp
import random
import threading
import time
from collections.abc import Callable

# Seconds an actor, or what a round started, may take to end: the failure
# path only, never the expected one
DUE = 10.0


class Round:
    """One round of a scenario: its actors, and the random choices they make
    (``rng``, ``jitter()``), seeded so a failing round can be replayed. Each
    actor draws from a stream of its own: a replay gives every actor the same
    choices, whatever order the threads draw in."""

    def __init__(self, number: int, seed: int) -> None:
        self.number = number
        self.seed = seed
        self._rng = random.Random(seed)  # outside the actors
        self._local = threading.local()  # .rng: an actor's own stream
        self._actors: list[Callable[[], None]] = []

    @property
    def rng(self) -> random.Random:
        """The random stream of the actor calling, seeded from the round's
        seed and the actor's place among them; outside an actor, the round's
        own."""
        rng: random.Random = getattr(self._local, "rng", self._rng)
        return rng

    def actor(self, fn: Callable[[], None]) -> None:
        """Run *fn* concurrently with the round's other actors."""
        self._actors.append(fn)

    def jitter(self) -> None:
        """Yield the CPU zero to three times, at random."""
        for _ in range(self.rng.randrange(4)):
            time.sleep(0)

    def run(self) -> None:
        """Start the actors together and join them all. An actor that raised
        fails the round with its error; one still running after DUE seconds
        fails it as a waiter that never woke."""
        errors: list[BaseException] = []
        start = threading.Barrier(len(self._actors))

        def go(i: int, fn: Callable[[], None]) -> None:
            self._local.rng = random.Random(f"{self.seed}/{i}")
            try:
                start.wait(DUE)  # a broken barrier is an error of the round
                fn()
            except BaseException as e:  # noqa: BLE001 - raised by run()
                errors.append(e)

        threads = [
            threading.Thread(target=go, args=(i, fn), name=f"actor-{i}", daemon=True)
            for i, fn in enumerate(self._actors)
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + DUE  # one for all of them
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        stuck = [t.name for t in threads if t.is_alive()]
        # The errors of those that ended name what may have kept them waiting
        assert not stuck, (
            f"actors still running, a waiter never woke: {stuck}; "
            f"errors of the others: {errors!r}"
        )
        if errors:
            raise errors[0]


def rounds(
    scenario: Callable[[Round], None], count: int, seed: int | None = None
) -> None:
    """Run *scenario* for *count* rounds; round n is seeded *seed* + n, with a
    random *seed* unless given. After each round, every thread and child
    process it started must be gone."""
    base = random.randrange(2**32) if seed is None else seed
    for number in range(count):
        before = _alive()
        try:
            scenario(Round(number, base + number))
            _left_behind(before)
        except Exception as e:  # an interruption (Ctrl-C) passes through
            raise AssertionError(
                f"interleaving round {number} failed; rounds(..., seed={base}) "
                "replays its choices"
            ) from e


def _alive() -> set[object]:
    """The threads and child processes alive now."""
    return set(threading.enumerate()) | set(mp.active_children())


def _left_behind(before: set[object]) -> None:
    """Fail if a thread or child process started since *before* is still
    alive after DUE seconds. Polled: nothing signals the last of them ending."""
    deadline = time.monotonic() + DUE
    while (extra := _alive() - before) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not extra, f"left behind by the round: {sorted(map(str, extra))}"
