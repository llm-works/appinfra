# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The steps of a cancel or kill: each is taken whatever another raises."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import NamedTuple

from ..task import _Task

Step = Callable[[], object]


class Marked(NamedTuple):
    """The tasks a cancel or kill marked, still to be told, and the interrupt
    that came meanwhile: run_each() raises it once they are. *pass_on* comes
    before those: each hands the cancel to a scope that passes it on itself."""

    tasks: list[_Task]
    interrupt: BaseException | None
    pass_on: Sequence[Step] = ()


def run_each(steps: Iterable[Step], interrupt: BaseException | None = None) -> None:
    """Call each of *steps*; *interrupt*, which came before, or else the first
    one a step raises is raised once all have been called."""
    for step in steps:
        try:
            step()
        except BaseException as e:
            interrupt = interrupt or e
    if interrupt is not None:
        try:
            raise interrupt
        finally:
            del interrupt  # its traceback holds this frame
