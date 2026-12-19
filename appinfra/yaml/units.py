# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Durations and sizes in config: what ``!duration`` and ``!size`` read."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from ..size import size_to_bytes
from ..time.delta import delta_to_secs

Kind = Literal["duration", "size"]

_PARSERS: dict[Kind, Callable[[Any], float | int]] = {
    "duration": delta_to_secs,
    "size": size_to_bytes,
}


@dataclass(frozen=True, slots=True)
class Quantity:
    """A ``!duration`` or ``!size`` value, kept with its kind while a config loads."""

    kind: Kind
    value: float | int | None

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
