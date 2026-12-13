# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A function marked on_io: under the tests' check, a call off a runtime's
I/O thread is recorded."""

from __future__ import annotations

import threading

from appinfra.runtime.chan import waiter
from appinfra.runtime.chan.waiter import on_io
from tests.helpers.rt_io import as_rt_io


@on_io
def doubled(x: int) -> int:
    """Return *x* doubled."""
    return 2 * x


class TestOnIo:
    def test_the_tests_run_with_the_check(self) -> None:
        assert waiter.CHECKS_ON_IO

    def test_a_call_on_rt_io_is_not_recorded(self) -> None:
        with as_rt_io():
            assert doubled(2) == 4
        assert waiter.OFF_IO == []

    def test_a_nested_block_leaves_the_outer_one_on_rt_io(self) -> None:
        with as_rt_io():
            with as_rt_io():
                pass
            assert doubled(4) == 8
        assert waiter.OFF_IO == []

    def test_a_call_off_rt_io_is_made_and_recorded(self) -> None:
        assert doubled(3) == 6
        recorded = list(waiter.OFF_IO)
        waiter.OFF_IO.clear()  # recorded on purpose: not this test's failure
        thread = threading.current_thread().name
        assert recorded == [f"doubled on {thread}"]
