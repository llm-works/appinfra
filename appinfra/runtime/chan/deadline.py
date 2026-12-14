# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Timeouts: their check, and a deadline that spreads one over several waits."""

from __future__ import annotations

import time


def check_valid(timeout: float | None) -> None:
    """Raise ValueError for a negative *timeout*."""
    if timeout is not None and timeout < 0:
        raise ValueError(f"timeout must be 0 or more, or None, not {timeout}")


def deadline_in(timeout: float | None) -> float | None:
    """The monotonic time *timeout* seconds from now; None without one."""
    return None if timeout is None else time.monotonic() + timeout


def time_left(deadline: float | None) -> float | None:
    """Seconds until *deadline*, never below 0; None without one."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
