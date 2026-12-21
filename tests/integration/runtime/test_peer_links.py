# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Chan homed in one child, used in another over a link of the two that
main brokers and does not carry."""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest

from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import Chan, ChanClosedError, Runtime, Target
from appinfra.runtime.core.cross.controls import child_endpoint
from tests.helpers.runtime import local_config

# Seconds a call expected to end now may take: the failure path, not a wait
DUE = 20.0
ROUND_TRIPS = 2000

Request = tuple[int, Chan[int]]


@pytest.fixture
def rt() -> Iterator[Runtime]:
    """A runtime with a real logger, which the children rebuild."""
    runtime = Runtime(
        LoggerFactory.create_root(LogConfig.from_params(level="warning")),
        local_config(),
    )
    runtime.start()
    yield runtime
    runtime.cancel().join()


def serve(out: Chan[Chan[Request]]) -> None:
    """The home: make the requests Chan, hand it out, and answer each request
    on the reply Chan it carries, until it is closed."""
    requests: Chan[Request] = Chan(64)
    out.send(requests, timeout=DUE)
    for x, reply in requests:
        reply.send(2 * x, timeout=DUE)


def _round_trips(requests: Chan[Request], count: int) -> tuple[list[int], float]:
    """*count* requests, each answered before the next: the answers, and the
    seconds they took."""
    answers = []
    begun = time.perf_counter()
    for x in range(count):
        reply: Chan[int] = Chan(1)
        requests.send((x, reply), timeout=DUE)
        answers.append(reply.recv(timeout=DUE))
    return answers, time.perf_counter() - begun


def use(requests: Chan[Request], out: Chan[tuple[list[int], bool]], count: int) -> None:
    """The user: *count* round trips; the answers, and whether the proxy is
    on a link other than the one to main."""
    answers, _ = _round_trips(requests, count)
    direct = requests._endpoint is not child_endpoint()  # type: ignore[attr-defined]
    out.send((answers, direct), timeout=DUE)
    requests.close()


def _links(rt: Runtime) -> set[frozenset[int]]:
    """The links main records between its children."""
    peers = rt._peers  # Private
    assert peers is not None and peers.broker is not None  # started, main's
    return peers.broker.links()


def _served(rt: Runtime) -> tuple[Chan[Request], object]:
    """A child serving requests, and the requests Chan main holds a proxy of."""
    handed: Chan[Chan[Request]] = Chan(1)
    home = rt.spawn(serve, handed, target=Target.ISOLATED)
    return handed.recv(timeout=DUE), home


class TestHandedAtStart:
    def test_the_user_calls_the_home_over_a_link_of_their_own(
        self, rt: Runtime
    ) -> None:
        requests, home = _served(rt)
        out: Chan[tuple[list[int], bool]] = Chan(1)
        user = rt.spawn(use, requests, out, 50, target=Target.ISOLATED)

        answers, direct = out.recv(timeout=DUE)
        user.wait(timeout=DUE)
        home.wait(timeout=DUE)  # type: ignore[attr-defined]

        assert answers == [2 * x for x in range(50)]
        assert direct
        assert _links(rt) == set()  # ended with its children

    def test_main_records_the_link_while_both_run(self, rt: Runtime) -> None:
        requests, home = _served(rt)
        go: Chan[None] = Chan(1)
        out: Chan[tuple[list[int], bool]] = Chan(1)
        user = rt.spawn(wait_then_use, requests, go, out, target=Target.ISOLATED)

        assert out.recv(timeout=DUE) == ([0], True)
        assert len(_links(rt)) == 1
        go.send(None, timeout=DUE)
        user.wait(timeout=DUE)
        home.wait(timeout=DUE)  # type: ignore[attr-defined]


def wait_then_use(
    requests: Chan[Request], go: Chan[None], out: Chan[tuple[list[int], bool]]
) -> None:
    """One round trip, its outcome sent; then wait for *go* and close."""
    answers, _ = _round_trips(requests, 1)
    out.send((answers, requests._endpoint is not child_endpoint()), timeout=DUE)  # type: ignore[attr-defined]
    go.recv(timeout=DUE)
    requests.close()


def take_and_use(
    box: Chan[Chan[Request]], out: Chan[tuple[list[int], bool]], count: int
) -> None:
    """Receive the requests Chan from main's *box*, then use it."""
    use(box.recv(timeout=DUE), out, count)


class TestHandedLater:
    def test_a_chan_received_from_main_is_used_over_a_link_of_its_own(
        self, rt: Runtime
    ) -> None:
        requests, home = _served(rt)
        box: Chan[Chan[Request]] = Chan(1)
        out: Chan[tuple[list[int], bool]] = Chan(1)
        user = rt.spawn(take_and_use, box, out, 20, target=Target.ISOLATED)
        box.send(requests, timeout=DUE)

        answers, direct = out.recv(timeout=DUE)
        user.wait(timeout=DUE)
        home.wait(timeout=DUE)  # type: ignore[attr-defined]

        assert answers == [2 * x for x in range(20)]
        assert direct


def collect(handed: Chan[Chan[bytes]], out: Chan[int]) -> None:
    """The home of an unbounded Chan: count its values until it is closed."""
    values: Chan[bytes] = Chan(None)
    handed.send(values, timeout=DUE)
    out.send(sum(1 for _ in values), timeout=DUE)


def burst(values: Chan[bytes], count: int, size: int) -> None:
    """Post *count* values of *size* bytes, close the Chan, and return at
    once: the child exits with most of them still unwritten."""
    for _ in range(count):
        values.post(bytes(size))
    values.close()


def test_values_posted_before_a_child_exits_arrive(rt: Runtime) -> None:
    handed: Chan[Chan[bytes]] = Chan(1)
    out: Chan[int] = Chan(1)
    home = rt.spawn(collect, handed, out, target=Target.ISOLATED)
    values = handed.recv(timeout=DUE)
    count = 200
    user = rt.spawn(burst, values, count, 1 << 18, target=Target.ISOLATED)

    assert out.recv(timeout=DUE) == count
    user.wait(timeout=DUE)
    home.wait(timeout=DUE)


def answer_once(out: Chan[Chan[Request]]) -> None:
    """A home that answers one request and returns, its Chan gone with it."""
    requests: Chan[Request] = Chan(1)
    out.send(requests, timeout=DUE)
    x, reply = requests.recv(timeout=DUE)
    reply.send(2 * x, timeout=DUE)


def outlive(requests: Chan[Request], gone: Chan[None], out: Chan[str]) -> None:
    """One round trip, then a send once the home has gone: what it raised."""
    _round_trips(requests, 1)
    gone.recv(timeout=DUE)
    try:
        requests.send((0, Chan(1)), timeout=DUE)
        out.send("sent", timeout=DUE)
    except ChanClosedError:
        out.send("ChanClosedError", timeout=DUE)


def test_the_homes_end_closes_the_chan_for_its_user(rt: Runtime) -> None:
    handed: Chan[Chan[Request]] = Chan(1)
    gone: Chan[None] = Chan(1)
    out: Chan[str] = Chan(1)
    home = rt.spawn(answer_once, handed, target=Target.ISOLATED)
    requests = handed.recv(timeout=DUE)
    user = rt.spawn(outlive, requests, gone, out, target=Target.ISOLATED)
    home.wait(timeout=DUE)
    gone.send(None, timeout=DUE)

    assert out.recv(timeout=DUE) == "ChanClosedError"
    user.wait(timeout=DUE)


def phased(
    requests: Chan[Request], go: Chan[None], out: Chan[float], count: int
) -> None:
    """A user of a pair: ready, then at go its round trips; their seconds."""
    _round_trips(requests, 1)  # the link made
    out.send(0.0, timeout=DUE)
    go.recv(timeout=4 * DUE)
    out.send(_round_trips(requests, count)[1], timeout=DUE)
    requests.close()


@pytest.mark.parametrize("pairs", [1, 4, 16])
def test_pairs_at_once(rt: Runtime, pairs: int) -> None:
    out: Chan[float] = Chan(pairs)
    gos: list[Chan[None]] = [Chan(1) for _ in range(pairs)]
    tasks = []
    for go in gos:
        requests, home = _served(rt)
        tasks.append(home)
        call = (phased, requests, go, out, ROUND_TRIPS)
        tasks.append(rt.spawn(*call, target=Target.ISOLATED))
    for _ in gos:
        assert out.recv(timeout=DUE) == 0.0
    for go in gos:
        go.send(None, timeout=DUE)
    seconds = max(out.recv(timeout=4 * DUE) for _ in gos)
    for task in tasks:
        task.wait(timeout=DUE)  # type: ignore[attr-defined]
    print(f"\n{pairs} pairs: {pairs * ROUND_TRIPS / seconds:,.0f} round trips/s")
