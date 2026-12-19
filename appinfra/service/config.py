# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services configuration."""

from __future__ import annotations

import threading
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
            # NaN too; a longer one the manager cannot wait: OverflowError
            if not 0 < value <= threading.TIMEOUT_MAX:
                raise ValueError(
                    f"{field} must be > 0 and at most threading.TIMEOUT_MAX "
                    f"({threading.TIMEOUT_MAX}), got {value!r}"
                )
