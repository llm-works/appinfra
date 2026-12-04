# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The end of a shutdown or flush: which tasks outlived their wait."""

from __future__ import annotations

import time

from .task import _in_task, _Task

# Seconds shutdown() waits for rt-io at least, once its budget is spent: an idle
# rt-io ends well within it, so it is joined; a busy one (a payload slow to
# encode or decode) adds at most this past the budget
IO_STOP_FLOOR = 0.1


def _unjoined(tasks: list[_Task], deadline: float) -> list[_Task]:
    """The *tasks* still running at *deadline*, each waited for until then,
    on a running loop as well. A task flushing the runtime does not wait for
    itself."""
    return [
        t
        for t in tasks
        if not _in_task(t) and not t.join(max(0.0, deadline - time.monotonic()))
    ]
