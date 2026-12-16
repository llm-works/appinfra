# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A link's frames as bytes: pack() and unpack()."""

from __future__ import annotations

import pickle

import pytest

from appinfra.runtime.chan.link import (
    Call,
    Cancel,
    Control,
    Frame,
    Release,
    Result,
    Return,
    Taken,
    pack,
    unpack,
)


@pytest.mark.parametrize(
    "frame",
    [
        Call(-3, 7, "send", b"args", 0.5),
        Result(3, value=b"v", seq=2),
        Result(4, error=b"e"),
        Result(5, cancelled=True),
        Cancel(3),
        Return(7, b"v", 2, 3),
        Taken(3),
        Release(7, 2),
        Control({"any": ["picklable", 1]}),
    ],
)
def test_a_frame_comes_back_as_it_was_packed(frame: Frame) -> None:
    assert unpack(pack(frame)) == frame


@pytest.mark.parametrize(
    "stray", [("stray", 1), (99, 1), (-1, "stray"), (True, 1), 7, (0, "too few")]
)
def test_bytes_of_no_frame_are_refused(stray: object) -> None:
    with pytest.raises(TypeError, match="unknown link frame"):
        unpack(pickle.dumps(stray))
