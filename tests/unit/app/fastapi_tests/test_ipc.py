# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""IPCChannel over an Inbox in this process, a task on the same loop playing the
parent. What the requests themselves do is tested with the runtime's Inbox."""

import asyncio
from unittest.mock import patch

import pytest

from appinfra.app.fastapi.config.ipc import IPCConfig
from appinfra.app.fastapi.runtime.ipc import IPCChannel
from appinfra.runtime import Inbox, StoppedError, StopSignal

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 30.0


def _channel(**config: object) -> tuple[IPCChannel, Inbox]:
    inbox = Inbox(IPCConfig(**config).inbox_config())  # type: ignore[arg-type]
    return IPCChannel(inbox.client()), inbox


@pytest.mark.asyncio
async def test_submit_returns_the_parents_answer() -> None:
    channel, inbox = _channel()
    submitting = asyncio.ensure_future(channel.submit("ab", DUE))
    key, data = await inbox.arecv(DUE)
    assert inbox.reply(key, data * 2)
    assert await submitting == "abab"


@pytest.mark.asyncio
async def test_stream_yields_the_parents_values() -> None:
    channel, inbox = _channel()
    values = channel.stream("abc", DUE)
    first = asyncio.ensure_future(anext(values))
    key, data = await inbox.arecv(DUE)
    for letter in data:
        inbox.reply(key, letter, final=letter == data[-1])
    assert [await first, *[value async for value in values]] == list("abc")


@pytest.mark.asyncio
async def test_the_health_counts_the_requests_not_answered() -> None:
    channel, inbox = _channel(max_pending=1)
    idle = {"pending_requests": 0, "max_pending": 1, "is_healthy": True}
    assert channel.health_status == idle
    submitting = asyncio.ensure_future(channel.submit("x", DUE))
    key, _ = await inbox.arecv(DUE)
    assert channel.pending_count == 1
    busy = {"pending_requests": 1, "max_pending": 1, "is_healthy": False}
    assert channel.health_status == busy
    inbox.reply(key, "done")
    await submitting
    assert channel.health_status == idle


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["submit", "stream"])
async def test_the_servers_stop_ends_the_wait(call: str) -> None:
    channel, inbox = _channel()
    stop = StopSignal()
    with patch("appinfra.app.fastapi.runtime.ipc._current_stop", lambda: stop):
        asked = getattr(channel, call)("x", DUE)
        waiting = asyncio.ensure_future(anext(asked) if call == "stream" else asked)
        await inbox.arecv(DUE)
    stop.set()
    with pytest.raises(StoppedError):
        await waiting
