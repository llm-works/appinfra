# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services configuration."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..runtime import Target


@dataclass(frozen=True)
class Config:
    """How a Services runs its services."""

    start_timeout: float = 30.0
    """Seconds a run has to be ready, from its start; past them it is stopped."""

    stop_timeout: float = 30.0
    """Seconds a stop of the Services takes at most, and a remove() by default;
    see docs/api/service.md."""

    target: Target = Target.SCHED
    """Where a service's runs go when neither spawn() nor its class names a
    target; SCHED needs a runtime built with ``spawner=``."""

    def __post_init__(self) -> None:
        for field in ("start_timeout", "stop_timeout"):
            value = getattr(self, field)
            if not 0 < value < math.inf:  # an infinite one the manager cannot wait
                raise ValueError(f"{field} must be finite and > 0, got {value!r}")
