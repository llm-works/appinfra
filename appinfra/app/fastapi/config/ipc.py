# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Inter-process communication configuration."""

from dataclasses import dataclass

from ....runtime import InboxConfig


@dataclass
class IPCConfig:
    """The subprocess's IPC: the limits of server.inbox, as InboxConfig has
    them, and whether /_health reports on it."""

    response_timeout: float = InboxConfig.response_timeout
    max_pending: int = InboxConfig.max_pending
    enable_health_reporting: bool = True
    max_unread: int | None = InboxConfig.max_unread

    def inbox_config(self) -> InboxConfig:
        """The config of server.inbox; ValueError for a limit it refuses."""
        return InboxConfig(
            max_unread=self.max_unread,
            max_pending=self.max_pending,
            response_timeout=self.response_timeout,
        )
