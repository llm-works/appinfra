# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A process forked while a runtime runs may not use the runtime: it has a copy
of each lock, held or not, and none of the threads that would release one."""

from __future__ import annotations

import os

_running: set[object] = set()  # the runtimes running in this process
_forked = False  # one ran as this process was forked


def began(runtime: object) -> None:
    """*runtime* runs, until ended()."""
    _running.add(runtime)


def ended(runtime: object) -> None:
    """*runtime* runs no more."""
    _running.discard(runtime)


def check() -> None:
    """Raise RuntimeError in a process forked while a runtime ran."""
    if _forked:
        raise RuntimeError(
            "this process was forked while a runtime ran, and may not use one: "
            "start it with the spawn or forkserver method"
        )


def _in_child() -> None:
    """A fork's child, before it runs on."""
    global _forked
    _forked = _forked or bool(_running)


if hasattr(os, "register_at_fork"):  # POSIX only; nothing forks elsewhere
    # What it would raise here is ignored: check() raises as the child goes on
    os.register_at_fork(after_in_child=_in_child)
