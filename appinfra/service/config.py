# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services configuration."""

from __future__ import annotations

from dataclasses import dataclass

from ..runtime import Target


@dataclass(frozen=True)
class Config:
    """How a Services runs its services."""

    target: Target = Target.SCHED
    """Where a service's runs go when neither spawn() nor its class names a
    target; SCHED needs a runtime built with ``spawner=``."""
