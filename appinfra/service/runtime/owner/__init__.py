# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The service Runtime's Owner: its one task, which holds every service's state.
The Owner (core) hands each request and each end of a service's step to the
part that acts on it: admission, lifecycle, health, restarts, stopping, each
a class over the state they share (base)."""

from .admission import MAX_DEPTH
from .base import _Drain
from .common import UP
from .core import Owner
from .messages import Ended, GiveUp, Ready, Services, Spawn, Stop, StopService

__all__ = [
    "MAX_DEPTH",
    "UP",
    "Ended",
    "GiveUp",
    "Owner",
    "Ready",
    "Services",
    "Spawn",
    "Stop",
    "StopService",
    "_Drain",
]
