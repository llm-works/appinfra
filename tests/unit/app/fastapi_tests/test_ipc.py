# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""IPCChannel over a requests Chan in this process: a task on the same loop
plays the parent."""

import asyncio
from typing import Any

import pytest

from appinfra.app.fastapi.config.ipc import IPCConfig
from appinfra.app.fastapi.runtime.ipc import Failure, Final, GaveUp, IPCChannel
from appinfra.runtime import Chan
from appinfra.runtime.chan import ClosedError

RUN = (1, 3)  # the subprocess run the channel stamps its requests with

# Seconds a wait expected to end now may take: the failure path, not a wait
DUE = 5.0


def _channel(capacity: int = 1, **config: object) -> tuple[IPCChannel, Chan]:
    requests: Chan = Chan(capacity)
    return IPCChannel(requests, IPCConfig(**config), RUN), requests  # type: ignore[arg-type]


async def _taken(requests: Chan) -> tuple[Any, Any]:
    """The next request's body and reply, as the parent takes it."""
    request = await requests.arecv(DUE)
    assert request.run == RUN
    return request.body, request.reply


class TestHealth:
    def test_an_idle_channel_reports_healthy(self) -> None:
        channel, _ = _channel(max_pending=50)
        assert channel.pending_count == 0
        assert channel.health_status == {
            "pending_requests": 0,
            "max_pending": 50,
            "is_healthy": True,
        }


class TestSubmit:
    @pytest.mark.asyncio
    async def test_the_reply_is_returned(self) -> None:
        channel, requests = _channel()

        async def parent() -> None:
            data, reply = await _taken(requests)
            reply.answer(data * 2)

        answering = asyncio.create_task(parent())
        assert await channel.submit("ab", timeout=5.0) == "abab"
        await answering

    @pytest.mark.asyncio
    async def test_a_request_in_flight_is_counted(self) -> None:
        channel, requests = _channel()
        submitting = asyncio.create_task(channel.submit("x", timeout=5.0))
        _, reply = await _taken(requests)  # the request is out: it waits
        assert channel.pending_count == 1
        reply.answer("done")
        assert await submitting == "done"
        assert channel.pending_count == 0

    @pytest.mark.asyncio
    async def test_replies_in_any_order_reach_their_own_submit(self) -> None:
        channel, requests = _channel(capacity=3)
        submits = [
            asyncio.create_task(channel.submit(i, timeout=5.0)) for i in range(3)
        ]
        taken = [await _taken(requests) for _ in submits]
        for data, reply in reversed(taken):
            reply.answer(data * 10)
        assert [await submit for submit in submits] == [0, 10, 20]

    @pytest.mark.asyncio
    async def test_a_failure_is_raised(self) -> None:
        channel, requests = _channel()
        submitting = asyncio.create_task(channel.submit("x", timeout=5.0))
        _, reply = await _taken(requests)
        reply.fail(LookupError("no such model"))
        with pytest.raises(LookupError):
            await submitting

    @pytest.mark.asyncio
    async def test_a_request_over_max_pending_is_refused(self) -> None:
        channel, requests = _channel(max_pending=0)
        with pytest.raises(RuntimeError, match="Max pending requests exceeded"):
            await channel.submit("x")
        assert len(requests) == 0

    @pytest.mark.asyncio
    async def test_the_timeout_covers_sending_the_request(self) -> None:
        """Nobody receives and the Chan has no room: the send times out."""
        channel, _ = _channel(capacity=0)
        with pytest.raises(TimeoutError):
            await channel.submit("x", timeout=0)
        assert channel.pending_count == 0

    @pytest.mark.asyncio
    async def test_a_submit_that_timed_out_tells_the_parent(self) -> None:
        channel, requests = _channel(capacity=2)
        with pytest.raises(TimeoutError):
            await channel.submit("x", timeout=0)
        sent = await requests.arecv(DUE)
        assert await requests.arecv(DUE) == GaveUp(RUN, sent.id)

    @pytest.mark.asyncio
    async def test_a_cancelled_submit_tells_the_parent(self) -> None:
        channel, requests = _channel(capacity=2)
        submitting = asyncio.create_task(channel.submit("x", timeout=5.0))
        sent = await requests.arecv(DUE)
        submitting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await submitting
        assert await requests.arecv(DUE) == GaveUp(RUN, sent.id)
        assert channel.pending_count == 0

    @pytest.mark.asyncio
    async def test_a_reply_after_a_timeout_is_dropped(self) -> None:
        """It reaches no later submit(): each has a reply of its own."""
        channel, requests = _channel(capacity=3)
        with pytest.raises(TimeoutError):
            await channel.submit("x", timeout=0)
        _, late = await _taken(requests)
        assert isinstance(await requests.arecv(DUE), GaveUp)
        submitting = asyncio.create_task(channel.submit("y", timeout=5.0))
        _, reply = await _taken(requests)
        late.answer("late")
        reply.answer("on time")
        assert await submitting == "on time"
        assert channel.pending_count == 0


class TestStream:
    @pytest.mark.asyncio
    async def test_values_up_to_the_final_one(self) -> None:
        channel, requests = _channel()

        async def parent() -> None:
            data, reply = await _taken(requests)
            for letter in data[:-1]:
                await reply.asend(letter)
            await reply.asend(Final(data[-1]))

        answering = asyncio.create_task(parent())
        assert [v async for v in channel.stream("abc", timeout=5.0)] == list("abc")
        await answering
        assert channel.pending_count == 0

    @pytest.mark.asyncio
    async def test_a_stream_closed_before_its_final_value_raises(self) -> None:
        """The parent ended it, a value failing to cross say: not a whole one."""
        channel, requests = _channel()

        async def parent() -> None:
            _, reply = await _taken(requests)
            await reply.asend("first")
            reply.close()

        answering = asyncio.create_task(parent())
        stream = channel.stream("x", timeout=5.0)
        assert await anext(stream) == "first"
        with pytest.raises(ClosedError, match="before its final value"):
            await anext(stream)
        await answering
        assert channel.pending_count == 0

    @pytest.mark.asyncio
    async def test_a_stream_over_max_pending_is_refused(self) -> None:
        channel, _ = _channel(max_pending=0)
        with pytest.raises(RuntimeError, match="Max pending requests exceeded"):
            async for _ in channel.stream("x"):
                pass

    @pytest.mark.asyncio
    async def test_a_stream_left_early_closes_its_reply(self) -> None:
        """The route stops reading: the parent's next value is refused."""
        channel, requests = _channel()
        stream = channel.stream("x", timeout=5.0)
        reading = asyncio.create_task(anext(stream))
        _, reply = await _taken(requests)
        await reply.asend("first")
        assert await reading == "first"
        await stream.aclose()
        with pytest.raises(ClosedError):
            await reply.asend("second")
        assert channel.pending_count == 0


class TestFailure:
    @pytest.mark.asyncio
    async def test_a_failure_in_a_stream_is_raised_after_the_values_before_it(
        self,
    ) -> None:
        channel, requests = _channel()

        async def parent() -> None:
            _, reply = await _taken(requests)
            await reply.asend("first")
            await reply.asend(Failure(LookupError("no such model")))

        answering = asyncio.create_task(parent())
        stream = channel.stream("x", timeout=5.0)
        assert await anext(stream) == "first"
        with pytest.raises(LookupError):
            await anext(stream)
        await answering
        assert channel.pending_count == 0


class TestReplyCapacity:
    @pytest.mark.asyncio
    async def test_a_reply_holds_up_to_reply_capacity_unread_values(self) -> None:
        channel, requests = _channel(reply_capacity=3)
        stream = channel.stream("x", timeout=5.0)
        reading = asyncio.create_task(anext(stream))
        _, reply = await _taken(requests)
        await reply.asend("first")
        assert await reading == "first"  # the route reads no more
        for i in range(3):
            await reply.asend(i, timeout=0)
        with pytest.raises(TimeoutError):
            await reply.asend(3, timeout=0)
        await stream.aclose()

    @pytest.mark.asyncio
    async def test_an_unbounded_reply_never_fills(self) -> None:
        channel, requests = _channel(reply_capacity=None)

        async def parent() -> None:
            _, reply = await _taken(requests)
            for i in range(99):
                reply.send(i, timeout=0)  # as the inbox sends
            reply.send(Final(99), timeout=0)

        answering = asyncio.create_task(parent())
        values = [v async for v in channel.stream("x", timeout=5.0)]
        assert values == list(range(100))
        await answering
