# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The runtime's protocol between processes: a process task's run and its
control frames (controls.py), the frames about one task each (frames.py),
the two sides of a task across a link: its handle (handle.py) and where it
runs (runner.py); the tasks a child asks the main runtime to spawn
(remote.py), those it spawns itself in a Scope of the main process
(joined.py), and those spawned elsewhere in a Scope made in it (added.py).
Built on chan's link; the rest of the runtime imports only the names here."""

from .added import TOLD, AddedTask, Adding, refuse_added, when_told
from .controls import (
    Added,
    Answer,
    Ask,
    Crossing,
    Linked,
    Report,
    at_child_added,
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
from .remote import SPAWN, Packed, RemoteTask, kind_for, packed, serve

__all__ = [
    "JOIN",
    "SPAWN",
    "TOLD",
    "Added",
    "AddedTask",
    "Adding",
    "Answer",
    "Ask",
    "Crossing",
    "Join",
    "Joined",
    "JoinedTask",
    "Linked",
    "Packed",
    "RemoteTask",
    "Handles",
    "Report",
    "at_child_added",
    "at_child_stop",
    "child_io",
    "child_lg",
    "kind_for",
    "open_child",
    "packed",
    "read_sent",
    "refuse_added",
    "report_child",
    "serve",
    "unknown",
    "when_told",
]
