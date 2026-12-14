# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime's protocol between processes: a process task's run and its
control frames (controls.py), the frames about one task each (frames.py),
the two sides of a task across a link: its handle (handle.py) and where it
runs (runner.py); the tasks a child asks the main runtime to spawn
(remote.py), and those it spawns itself in a Scope of the main process
(joined.py). Built on chan's link; the rest of the runtime imports only the
names here."""

from .controls import (
    Answer,
    Ask,
    Crossing,
    Linked,
    Log,
    Report,
    at_child_stop,
    child_io,
    child_lg,
    open_child,
    read_sent,
    report_child,
)
from .frames import unknown
from .handle import Handles
from .joined import JOIN, Join, Joined, JoinedTask
from .remote import SPAWN, Packed, RemoteTask, packed, serve

__all__ = [
    "JOIN",
    "SPAWN",
    "Answer",
    "Ask",
    "Crossing",
    "Join",
    "Joined",
    "JoinedTask",
    "Linked",
    "Log",
    "Packed",
    "RemoteTask",
    "Handles",
    "Report",
    "at_child_stop",
    "child_io",
    "child_lg",
    "open_child",
    "packed",
    "read_sent",
    "report_child",
    "serve",
    "unknown",
]
