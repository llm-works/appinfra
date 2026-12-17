# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Inter-process communication configuration."""

from dataclasses import dataclass


@dataclass
class IPCConfig:
    """The subprocess's IPC: requests in flight past max_pending are refused,
    a stream holds reply_capacity values unread (None: no limit)."""

    response_timeout: float = 60.0
    max_pending: int = 100
    enable_health_reporting: bool = True
    reply_capacity: int | None = 64
