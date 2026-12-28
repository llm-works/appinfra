# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Errors of channels."""

from typing import Any


class StoppedError(Exception):
    """A wait ended because the stop it was given was set: raised by a
    channel wait given ``stop=``, and by whoever else waits with a stop."""

    # What was cancelled, for a spawn refused (core/cancel/refusal.py). A slot,
    # as it does not pickle: the error crosses to another process without it
    __slots__ = ("_cancelled",)
    _cancelled: Any


class ClosedError(Exception):
    """The channel is closed: a send on it, or a receive once it is drained.
    From select(), *index* is the position of the case whose channel it is."""

    index: int | None = None


class BacklogError(Exception):
    """An Inbox ended the answer to a request, as its caller had left too much
    of it unread."""


class ResponseError(Exception):
    """A Correlator's reply that its *failed* function calls a failure; the
    reply is *response*."""

    def __init__(self, response: object) -> None:
        super().__init__(f"failed response: {response!r}")
        self.response = response
