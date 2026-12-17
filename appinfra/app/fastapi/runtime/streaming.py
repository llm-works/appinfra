# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""IPCStreamingResponse: a streamed response that closes its body as it ends."""

from __future__ import annotations

from typing import Any

from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


class IPCStreamingResponse(StreamingResponse):
    """A StreamingResponse that closes its body as the response ends, its
    client gone included, so an ipc.stream() body stops the parent's sends.
    A generator wrapping ipc.stream() iterates it in contextlib.aclosing()."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, then close the body."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose: Any = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                await aclose()
