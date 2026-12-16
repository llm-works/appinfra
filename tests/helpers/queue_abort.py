# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Run as a process of its own: the link benchmark's Queue stream, aborted
with values still waiting to reach a child that reads none. The process
should end with the abort's error, not wait for them at exit."""

from __future__ import annotations  # Queue[...] is not subscriptable on 3.11

import threading
from multiprocessing.queues import Queue
from typing import Any

from appinfra.runtime.bench import link as link_module


def stall(values: Queue[bytes], done: Queue[bool], count: int) -> None:
    """In the child: say it runs, then read nothing until killed."""
    done.put(True)
    threading.Event().wait()


def aborted(count: int, put: Any, taken: Any) -> None:
    """Queue every value, more than a pipe holds, then abort."""
    for _ in range(count):
        put()
    raise RuntimeError("aborted")


if __name__ == "__main__":
    link_module.take_queue = stall  # type: ignore[assignment]
    link_module._stream = aborted  # type: ignore[assignment]
    link_module._queue_stream(20_000, bytes(200))
