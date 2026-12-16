# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""IPCChannel over a requests Chan in this process: a task on the same loop
plays the parent."""

import asyncio

import pytest

from appinfra.app.fastapi.config.ipc import IPCConfig
from appinfra.app.fastapi.runtime.ipc import Failure, IPCChannel, Slot
from appinfra.runtime import Chan
from appinfra.runtime.chan import ClosedError


def _channel(capacity: int = 1, **config: object) -> tuple[IPCChannel, Chan]:
    requests: Chan = Chan(capacity)
    return IPCChannel(requests, IPCConfig(**config)), requests  # type: ignore[arg-type]


class TestHealth:
    def test_an_idle_channel_reports_healthy(self) -> None:
        channel, _ = _channel(max_pending=50)
        assert channel.pending_count == 0
        assert channel.health_status == {
            "pending_requests": 0,
            "max_pending": 50,
            "is_healthy": True,
        }


def _answer(slot: Slot, value: object) -> None:
    """Reply on *slot* as the parent's inbox does."""
    slot.replies.post((slot.number, value))


class TestSubmit:
    @pytest.mark.asyncio
    async def test_the_reply_is_returned(self) -> None:
        channel, requests = _channel()

        async def parent() -> None:
            data, slot = await requests.arecv()
            _answer(slot, data * 2)

        answering = asyncio.create_task(parent())
        assert await channel.submit("ab", timeout=5.0) == "abab"
        await answering

    @pytest.mark.asyncio
    async def test_a_request_in_flight_is_counted(self) -> None:
        channel, requests = _channel()
        submitting = asyncio.create_task(channel.submit("x", timeout=5.0))
        _, slot = await requests.arecv()  # the request is out: it waits
        assert channel.pending_count == 1
        _answer(slot, "done")
        assert await submitting == "done"
        assert channel.pending_count == 0

    @pytest.mark.asyncio
    async def test_replies_in_any_order_reach_their_own_submit(self) -> None:
        channel, requests = _channel(capacity=3)
        submits = [
            asyncio.create_task(channel.submit(i, timeout=5.0)) for i in range(3)
        ]
        taken = [await requests.arecv() for _ in submits]
        assert len({slot.replies for _, slot in taken}) == 1  # one Chan for all
        for data, slot in reversed(taken):
            _answer(slot, data * 10)
        assert [await submit for submit in submits] == [0, 10, 20]

    @pytest.mark.asyncio
    async def test_a_failure_is_raised(self) -> None:
        channel, requests = _channel()
        submitting = asyncio.create_task(channel.submit("x", timeout=5.0))
        _, slot = await requests.arecv()
        _answer(slot, Failure(LookupError("no such model")))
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
    async def test_a_reply_after_a_timeout_is_dropped(self) -> None:
        """It reaches no later submit(): each waits for its own number."""
        channel, requests = _channel(capacity=2)
        with pytest.raises(TimeoutError):
            await channel.submit("x", timeout=0)
        _, late = await requests.arecv()
        submitting = asyncio.create_task(channel.submit("y", timeout=5.0))
        _, slot = await requests.arecv()
        _answer(late, "late")
        _answer(slot, "on time")
        assert await submitting == "on time"
        assert channel.pending_count == 0


class TestStream:
    @pytest.mark.asyncio
    async def test_values_until_the_reply_is_closed(self) -> None:
        channel, requests = _channel()

        async def parent() -> None:
            data, reply = await requests.arecv()
            for letter in data:
                await reply.asend(letter)
            reply.close()

        answering = asyncio.create_task(parent())
        assert [v async for v in channel.stream("abc", timeout=5.0)] == list("abc")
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
        _, reply = await requests.arecv()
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
            _, reply = await requests.arecv()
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
        _, reply = await requests.arecv()
        await reply.asend("first")
        assert await reading == "first"  # the route reads no more
        for i in range(3):
            await reply.asend(i, timeout=0)
        with pytest.raises(TimeoutError):
            await reply.asend(3, timeout=0)
        await stream.aclose()

    @pytest.mark.asyncio
    async def test_an_unbounded_reply_takes_posts(self) -> None:
        channel, requests = _channel(reply_capacity=None)

        async def parent() -> None:
            _, reply = await requests.arecv()
            for i in range(100):
                reply.post(i)
            reply.close()

        answering = asyncio.create_task(parent())
        values = [v async for v in channel.stream("x", timeout=5.0)]
        assert values == list(range(100))
        await answering
