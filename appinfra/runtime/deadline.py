# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Deadlines: a timeout spread over several waits."""

from __future__ import annotations

import time


def _deadline(timeout: float | None) -> float | None:
    """The monotonic time *timeout* seconds from now; None without one."""
    return None if timeout is None else time.monotonic() + timeout


def _left(deadline: float | None) -> float | None:
    """Seconds until *deadline*, never below 0; None without one."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())
