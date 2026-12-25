# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The subprocess's side of its IPC: requests to the parent's server.inbox."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from ....runtime import InboxClient
from ....runtime.core.task import _current_stop


class IPCChannel:
    """Requests from the subprocess's routes to the parent, on
    request.app.state.ipc_channel. Its calls raise as an InboxClient's do, and
    StoppedError once the server is being stopped."""

    def __init__(self, client: InboxClient) -> None:
        self._client = client

    @property
    def pending_count(self) -> int:
        """Requests not answered yet."""
        return self._client.pending_count

    @property
    def health_status(self) -> dict[str, Any]:
        """pending_requests, max_pending, and is_healthy: under max_pending."""
        pending, most = self._client.pending_count, self._client.config.max_pending
        return {
            "pending_requests": pending,
            "max_pending": most,
            "is_healthy": pending < most,
        }

    async def submit(self, request: Any, timeout: float | None = None) -> Any:
        """Send *request* to the parent and return its answer, within *timeout*
        seconds (None: the configured response_timeout)."""
        return await self._client.asubmit(request, timeout, stop=_current_stop())

    def stream(self, request: Any, timeout: float | None = None) -> AsyncIterator[Any]:
        """Send *request* to the parent and yield the values of its answer, each
        within *timeout*; close it as the response ends, as
        IPCStreamingResponse does."""
        return self._client.astream(request, timeout, stop=_current_stop())
