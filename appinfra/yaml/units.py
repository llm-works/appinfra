# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Durations and sizes in config: what ``!duration`` and ``!size`` read."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from ..size import InvalidSizeError, size_to_bytes
from ..time.delta import InvalidDurationError, delta_to_secs

Kind = Literal["duration", "size"]

# A whole number of bytes, written without a unit
_BYTES = re.compile(r"\d+")


def as_seconds(value: str | int | float) -> float:
    """*value* in seconds: a number, or a duration such as "500ms" or "1h30m".

    Raises:
        ValueError: If *value* is neither, or is negative or not finite.
    """
    if isinstance(value, bool):
        raise ValueError(f"not a duration: {value!r}")
    if isinstance(value, int | float):
        secs = float(value)
    else:
        try:
            secs = float(value)
        except ValueError:
            try:
                secs = delta_to_secs(value)
            except InvalidDurationError:
                raise ValueError(f"not a duration: {value!r}") from None
    if not 0 <= secs < math.inf:
        raise ValueError(f"a duration is finite and not negative, not {value!r}")
    return secs


def as_bytes(value: str | int) -> int:
    """*value* in bytes: a whole number, or a size such as "256KB" (KB is 1024).

    Raises:
        ValueError: If *value* is neither, or is negative.
    """
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ValueError(f"not a size: {value!r}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"a size is not negative, not {value!r}")
        return value
    text = value.strip()
    if _BYTES.fullmatch(text):
        return int(text)
    try:
        return size_to_bytes(text)
    except InvalidSizeError:
        raise ValueError(f"not a size: {value!r}") from None


_PARSERS: dict[Kind, Callable[[Any], float | int]] = {
    "duration": as_seconds,
    "size": as_bytes,
}


@dataclass(frozen=True, slots=True)
class Quantity:
    """A ``!duration`` or ``!size`` value, kept with its kind while a config loads."""

    kind: Kind
    value: float | int

    @classmethod
    def parse(cls, kind: Kind, text: str) -> Quantity:
        """The *kind* of quantity *text* gives; ValueError if it gives none."""
        return cls(kind, _PARSERS[kind](text))

    def __str__(self) -> str:
        return str(self.value)


def plain(data: Any) -> Any:
    """*data* with each Quantity in it replaced by its value, in place."""
    if isinstance(data, Quantity):
        return data.value
    if isinstance(data, dict):
        for k, v in data.items():
            data[k] = plain(v)
    elif isinstance(data, list):
        data[:] = [plain(v) for v in data]
    return data
