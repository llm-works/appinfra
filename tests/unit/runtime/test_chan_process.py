# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Chan in its own process: what a send stores, and what may be pickled."""

from __future__ import annotations

import pickle
import threading
from typing import Any

import pytest

from appinfra.runtime import Chan, select
from appinfra.runtime import ChanSend as Send


class TestSend:
    """A value is copied only as it crosses to another process: a send in
    the Chan's own process stores the value itself, whether the Chan may
    cross or not."""

    @pytest.mark.parametrize("process", [True, False])
    def test_a_send_stores_the_value_itself(self, process: bool) -> None:
        sent = {"a": [1, 2]}
        ch: Chan[Any] = Chan(1, process=process)
        ch.send(sent)
        assert ch.recv(timeout=0) is sent

    def test_a_select_send_stores_the_value_itself(self) -> None:
        sent = {"a": [1, 2]}
        ch: Chan[Any] = Chan(1)
        assert select(Send(ch, sent), timeout=0) == (0, None)
        assert ch.recv(timeout=0) is sent

    def test_a_value_that_cannot_be_pickled_is_sent(self) -> None:
        """Nothing is pickled until a value crosses: a lock stays usable
        between the Chan's own tasks."""
        lock = threading.Lock()
        ch: Chan[Any] = Chan(1)
        ch.send(lock)
        assert ch.recv(timeout=0) is lock

    def test_a_chan_in_a_value_is_kept_as_itself(self) -> None:
        """A channel is a reference, as in Go: a reply channel inside a
        message is the same channel on the receiving side."""
        reply: Chan[Any] = Chan(1)
        ch: Chan[Any] = Chan(1)
        ch.send(("ask", reply))
        _, got = ch.recv(timeout=0)
        assert got is reply


class TestPickle:
    def test_a_chan_that_stays_local_is_refused(self) -> None:
        with pytest.raises(TypeError, match="process=False"):
            pickle.dumps(Chan(1, process=False))

    def test_a_chan_is_refused_outside_a_link(self) -> None:
        with pytest.raises(TypeError, match="link"):
            pickle.dumps(Chan(1))
