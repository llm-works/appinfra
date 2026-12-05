# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A job argument a Scheduler worker cannot restore."""

from __future__ import annotations

import os
from typing import Any


def _restore_where_made(pid: int, error: type[Exception]) -> RestoresWhereMade:
    if os.getpid() != pid:
        raise error("restored in another process")
    return RestoresWhereMade(error)


class RestoresWhereMade:
    """Pickles, and restores in the process that pickled it: the copy made as
    its job is sent. In a worker, restoring it raises *error* in the
    runner's receive, where no job is known yet to report."""

    def __init__(self, error: type[Exception]) -> None:
        self.error = error

    def __reduce__(self) -> tuple[Any, ...]:
        return (_restore_where_made, (os.getpid(), self.error))
