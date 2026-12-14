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
from .endpoint import Endpoint
from .proxy import _ChanProxy


class Far(Protocol):
    """The far side of a link, as its child gets it: picklable while the
    child starts."""

    def endpoint(self) -> Endpoint:
        """In the child: its endpoint of the link, opened on the first call."""


@contextlib.contextmanager
def handing(endpoint: Endpoint, far: Far) -> Iterator[None]:
    """Context of a child's start, on this thread: a Chan pickled in it
    crosses the link of *endpoint*, to the endpoint *far* gives the child."""
    _starting.reference = functools.partial(_reference, endpoint, far)
    try:
        yield
    finally:
        del _starting.reference


def _reference(endpoint: Endpoint, far: Far, chan: Chan[Any]) -> tuple[Any, ...]:
    """The reduction of *chan* for the child. A proxy, of another link,
    crosses as a Chan homed here, its calls relayed (relay.py)."""
    return (_arrived, (endpoint.home.register(chan), far))


def _arrived(object_id: int, far: Far) -> _ChanProxy[Any]:
    """In the child: the proxy of the Chan *object_id* homed at the parent."""
    proxy: _ChanProxy[Any] = far.endpoint().proxy(object_id)
    return proxy
