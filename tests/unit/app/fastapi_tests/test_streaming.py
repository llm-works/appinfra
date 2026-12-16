# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""IPCStreamingResponse closes its body as the response ends."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from starlette.requests import ClientDisconnect

from appinfra.app.fastapi.runtime.streaming import IPCStreamingResponse

_SCOPE = {"type": "http", "asgi": {"spec_version": "2.4"}}


class _Body:
    """A body that records whether it was closed, and what it yielded."""

    def __init__(self) -> None:
        self.closed = False
        self.sent = 0

    async def values(self) -> AsyncIterator[bytes]:
        try:
            while True:
                self.sent += 1
                yield b"x"
        finally:
            self.closed = True


async def _receive() -> dict[str, Any]:
    return {"type": "http.disconnect"}


@pytest.mark.asyncio
async def test_a_finished_response_leaves_its_body_closed() -> None:
    async def three() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b"x"

    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    body = three()
    await IPCStreamingResponse(body)(_SCOPE, _receive, send)
    assert [m.get("body") for m in messages[1:]] == [b"x", b"x", b"x", b""]
    with pytest.raises(StopAsyncIteration):
        await anext(body)


@pytest.mark.asyncio
async def test_a_client_gone_mid_stream_closes_the_body() -> None:
    """The send fails, as it does once the client went: the body is closed
    then, not when it is garbage collected."""
    body = _Body()
    values = body.values()

    async def send(message: dict[str, Any]) -> None:
        if body.sent >= 2:
            raise OSError("client gone")

    with pytest.raises(ClientDisconnect):
        await IPCStreamingResponse(values)(_SCOPE, _receive, send)
    assert body.closed
