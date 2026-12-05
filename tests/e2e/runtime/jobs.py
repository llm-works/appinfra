# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Jobs the e2e scripts spawn: importable, as a child process loads them by name."""

from __future__ import annotations

from appinfra.runtime import Chan, this_task


def parked(started: Chan[bool]) -> None:
    """Say it has started, wait for its stop, then print that it was stopped."""
    started.send(True)
    this_task().token.wait()
    print("stopped", flush=True)
