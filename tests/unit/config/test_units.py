# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Duration and Size as pydantic field types."""

from __future__ import annotations

import pytest

pydantic = pytest.importorskip("pydantic")

from appinfra.config import DatabaseConfig, Duration, Size  # noqa: E402


class Settings(pydantic.BaseModel):
    timeout: Duration = 1.0
    buffer: Size = 0


@pytest.mark.parametrize(
    ("given", "timeout", "buffer"),
    [
        ({"timeout": "1.5h", "buffer": "256KB"}, 5400.0, 262144),
        ({"timeout": 3, "buffer": 10}, 3.0, 10),
        ({"timeout": "30", "buffer": "4096"}, 30.0, 4096),
    ],
)
def test_a_field_takes_a_number_or_a_string_of_its_kind(
    given: dict, timeout: float, buffer: int
) -> None:
    settings = Settings(**given)
    assert (settings.timeout, settings.buffer) == (timeout, buffer)
    assert (type(settings.timeout), type(settings.buffer)) == (float, int)


@pytest.mark.parametrize(
    "given",
    [
        {"timeout": "soon"},
        {"timeout": -1},
        {"timeout": None},
        {"buffer": 1.5},
        {"buffer": "big"},
        {"buffer": None},
    ],
)
def test_a_value_not_of_its_kind_is_refused(given: dict) -> None:
    with pytest.raises(pydantic.ValidationError):
        Settings(**given)


def test_size_reads_kb_as_1024_unlike_bytesize() -> None:
    assert Settings(buffer="1KB").buffer == 1024


def test_the_database_schema_takes_only_what_its_code_reads() -> None:
    """The DB code reads the raw value: a number passes, "500ms" (which only a
    !duration tag turns into one) does not."""
    assert DatabaseConfig(url="postgresql://h/db", pool_timeout=0.5).pool_timeout == 0.5
    for field in ("pool_timeout", "retry_delay"):
        with pytest.raises(pydantic.ValidationError):
            DatabaseConfig(url="postgresql://h/db", **{field: "500ms"})
