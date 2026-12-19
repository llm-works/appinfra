# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Chans handed to a child process as it starts: one pickled in what the child
is started with crosses the link to it, and is rebuilt there as a proxy."""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Iterator
from typing import Any, Protocol

from .chan import Chan, _starting
from .codec import arrived, far_token
from .endpoint import Endpoint
from .link import Token
from .proxy import _ChanProxy


class Opener(Protocol):
    """What opens the child's endpoint of a link, as the child gets it:
    picklable while the child starts."""

    def endpoint(self) -> Endpoint:
        """In the child: its endpoint of the link, opened on the first call."""


@contextlib.contextmanager
def handing(endpoint: Endpoint, opener: Opener) -> Iterator[None]:
    """Context of a child's start, on this thread: a Chan pickled in it
    crosses the link of *endpoint*, to the endpoint *opener* opens in the
    child."""
    _starting.reference = functools.partial(_reference, endpoint, opener)
    try:
        yield
    finally:
        del _starting.reference


def _reference(endpoint: Endpoint, opener: Opener, chan: Chan[Any]) -> tuple[Any, ...]:
    """The reduction of *chan* for the child. A proxy, of another link, is
    handed to the child by its home, over a link of the two (peers.py)."""
    if isinstance(chan, _ChanProxy):
        far = chan._endpoint
        token = far_token(endpoint, chan)
        far.hand(chan._object_id, endpoint.peer, token)
        return (_arrived_far, (far.peer, token, opener))
    return (_arrived, (endpoint.home.register(chan), chan._bounded(), opener))


def _arrived(object_id: int, bounded: bool, opener: Opener) -> _ChanProxy[Any]:
    """In the child: the proxy of the Chan *object_id* homed at the parent,
    a Chan with a capacity if *bounded*."""
    proxy: _ChanProxy[Any] = opener.endpoint().proxy(object_id, bounded)
    return proxy


def _arrived_far(home: int, token: Token, opener: Opener) -> Chan[Any]:
    """In the child: the proxy of the Chan *home* names as *token*, on the
    child's link to it; waits for the naming."""
    return arrived(opener.endpoint().peers, home, token)
