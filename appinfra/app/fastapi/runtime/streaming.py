# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""IPCStreamingResponse: a streamed response that closes its body as it ends."""

from __future__ import annotations

from typing import Any

from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


class IPCStreamingResponse(StreamingResponse):
    """A StreamingResponse that closes its body once the response ends,
    finished or its client gone.

    StreamingResponse stops reading its body when the client goes, but
    leaves it open until it is garbage collected: an ipc.stream() so left
    keeps the parent sending to a request nobody reads. A body that wraps
    ipc.stream() in a generator of its own should iterate it inside
    ``contextlib.aclosing()``, so closing the outer one closes it too.

    Example:
        async def chat(request: Request) -> IPCStreamingResponse:
            ipc = request.app.state.ipc_channel
            return IPCStreamingResponse(ipc.stream(prompt), media_type="text/plain")
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, then close the body."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose: Any = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                await aclose()
