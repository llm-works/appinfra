# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""StopSignal in a forked child: its copy is the child's own."""

import multiprocessing as mp

import pytest

from appinfra.runtime import StopSignal


def _stop(signal: StopSignal) -> None:
    """Child target: stop the signal the child got as a copy of the parent's."""
    signal.set()
    assert signal.is_set()
    assert signal.wait(timeout=1.0)


@pytest.mark.skipif(
    "fork" not in mp.get_all_start_methods(), reason="needs the fork start method"
)
def test_a_forked_child_stops_its_copy_alone():
    signal = StopSignal()
    process = mp.get_context("fork").Process(target=_stop, args=(signal,), daemon=True)
    try:
        process.start()
        process.join(timeout=10.0)  # the deadline is the failure path
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join(5.0)
    assert not signal.is_set()
