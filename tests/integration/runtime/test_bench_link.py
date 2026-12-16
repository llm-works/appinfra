# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The link benchmark's least round trip, when its child cannot start."""

from __future__ import annotations

import multiprocessing
import socket
from typing import Any

import pytest

from appinfra.runtime.bench import link as link_module


class _NoStart(multiprocessing.Process):
    """A child process that fails to start."""

    def start(self) -> None:
        raise OSError("no fork")


class _Context:
    """A process context whose children fail to start."""

    def Process(self, **kwargs: Any) -> _NoStart:  # noqa: N802 (as the context's)
        return _NoStart(**kwargs)


def test_a_child_that_cannot_start_raises_its_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[socket.socket] = []
    socketpair = socket.socketpair

    def recorded() -> tuple[socket.socket, socket.socket]:
        pair = socketpair()
        made.extend(pair)
        return pair

    monkeypatch.setattr(link_module, "_context", _Context)
    monkeypatch.setattr(link_module.socket, "socketpair", recorded)
    with pytest.raises(OSError, match="no fork"):
        link_module._socket_round_trip(1, b"x")
    assert len(made) == 2
    assert all(end.fileno() == -1 for end in made)  # both closed
