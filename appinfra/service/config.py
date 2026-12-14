# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Services configuration."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    """How a Services runs its services."""

    start_timeout: float = 30.0
    """Seconds a service has from its spawn to be ready; past them it is stopped."""

    def __post_init__(self) -> None:
        if not self.start_timeout > 0:
            raise ValueError(f"start_timeout must be > 0, got {self.start_timeout!r}")
