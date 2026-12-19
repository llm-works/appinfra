# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Pydantic field types for durations and sizes.

A field typed ``Duration`` takes float seconds or a duration such as ``"5s"``;
one typed ``Size`` takes int bytes or a size such as ``"256KB"`` (KB is 1024,
unlike pydantic's ``ByteSize``). Either way the field holds a plain number.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from ..size import size_to_bytes
from ..time.delta import delta_to_secs


class _Parsed:
    """Annotated metadata: pydantic runs *parse* on a value before its own check."""

    def __init__(self, parse: Callable[[Any], float | int]) -> None:
        self._parse = parse

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        # pydantic is optional: imported only when a model is built
        from pydantic_core import core_schema

        return core_schema.no_info_before_validator_function(
            self._parse, handler(source)
        )


Duration = Annotated[float, _Parsed(delta_to_secs)]
Size = Annotated[int, _Parsed(size_to_bytes)]
