# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A wait of appinfra.stop ends as another thread sets its stop."""

import threading
from collections.abc import Callable

import pytest

from appinfra.runtime import StopSignal
from appinfra.stop import Stop, StopEvent, StoppedError, sleep, wait

# Seconds a wait that is to end early would take: the failure path, never waited out
LONG = 60.0


class _Watched:
    """A stop that tells when a wait on it has begun."""

    def __init__(self, stop: Stop) -> None:
        self.entered = threading.Event()
        self.is_set = stop.is_set
        self._stop = stop

    def on_set(self, wake: Callable[[], None]) -> Callable[[], None]:
        undo = self._stop.on_set(wake)
        self.entered.set()
        return undo


@pytest.mark.parametrize("make", [StopEvent, StopSignal])
@pytest.mark.parametrize(
    "blocks",
    [
        pytest.param(lambda stop: sleep(LONG, stop), id="sleep"),
        pytest.param(lambda stop: wait(threading.Event(), LONG, stop), id="wait"),
        pytest.param(lambda stop: wait(threading.Event(), None, stop), id="for good"),
    ],
)
def test_a_stop_ends_the_wait(
    make: Callable[[], StopEvent | StopSignal], blocks: Callable[[Stop], object]
) -> None:
    stop = make()
    watched = _Watched(stop)
    setter = threading.Thread(
        target=lambda: watched.entered.wait(LONG) and stop.set(), daemon=True
    )
    setter.start()
    with pytest.raises(StoppedError):
        blocks(watched)
    setter.join(LONG)
