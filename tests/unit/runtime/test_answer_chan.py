# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A reply's Chan, told an answer did not unpickle: it answers with why."""

from __future__ import annotations

import pytest

from appinfra.runtime import ChanReply


class _UnprintableError(Exception):
    """An error whose repr() and str() raise."""

    def __repr__(self) -> str:
        raise ValueError("cannot be printed")

    def __str__(self) -> str:
        raise ValueError("cannot be printed")


def test_an_unprintable_error_still_answers() -> None:
    """Named by its type, kept as the cause: the caller's wait ends."""
    reply: ChanReply[int] = ChanReply()
    error = _UnprintableError()
    reply._chan._undeliverable(error)  # Private: as the home calls it
    with pytest.raises(
        RuntimeError, match="could not be sent: _UnprintableError"
    ) as caught:
        reply.wait(0)
    assert caught.value.__cause__ is error
