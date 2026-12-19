# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The !duration and !size tags, their chains with !env, and their parsers."""

from __future__ import annotations

import math

import pytest
import yaml

from appinfra.yaml import load
from appinfra.yaml.types import DeepMergeDict
from appinfra.yaml.units import Quantity, as_bytes, as_seconds, plain


class TestAsSeconds:
    @pytest.mark.parametrize(
        ("value", "seconds"),
        [
            ("1.5h", 5400.0),
            ("500ms", 0.5),
            ("1m30s", 90.0),
            ("30", 30.0),
            ("0.25", 0.25),
            (2, 2.0),
            (0, 0.0),
            (1.5, 1.5),
        ],
    )
    def test_a_duration_or_a_number_is_seconds(
        self, value: str | float, seconds: float
    ) -> None:
        result = as_seconds(value)
        assert result == seconds
        assert type(result) is float

    @pytest.mark.parametrize(
        "value", ["soon", "5x", "", "-1", -1, "inf", math.inf, math.nan, True]
    )
    def test_anything_else_is_refused(self, value: object) -> None:
        with pytest.raises(ValueError):
            as_seconds(value)  # type: ignore[arg-type]


class TestAsBytes:
    @pytest.mark.parametrize(
        ("value", "nbytes"),
        [
            ("256KB", 256 * 1024),
            ("256KiB", 256 * 1024),
            ("1.5MB", 3 << 19),
            ("500B", 500),
            ("4096", 4096),
            (" 64 ", 64),
            (0, 0),
            (65536, 65536),
        ],
    )
    def test_a_size_or_a_whole_number_is_bytes(
        self, value: str | int, nbytes: int
    ) -> None:
        result = as_bytes(value)
        assert result == nbytes
        assert type(result) is int

    @pytest.mark.parametrize("value", ["big", "1.5", "-1", -1, 1.5, "", False])
    def test_anything_else_is_refused(self, value: object) -> None:
        with pytest.raises(ValueError):
            as_bytes(value)  # type: ignore[arg-type]


class TestTags:
    def test_a_tagged_value_loads_as_a_plain_number(self) -> None:
        data = load("a: !duration 1.5h\nb: !size 256KB\nc: !duration 30\n")
        assert data == {"a": 5400.0, "b": 262144, "c": 30.0}
        assert [type(v) for v in data.values()] == [float, int, float]

    def test_a_tagged_item_of_a_list(self) -> None:
        assert load("a:\n  - !size 1KB\n  - !duration 2s\n") == {"a": [1024, 2.0]}

    def test_an_alias_and_a_merge_key_carry_the_value(self) -> None:
        data = load("base: &b {t: !duration 5s}\nx:\n  <<: *b\ny: *b\n")
        assert data["x"] == data["y"] == {"t": 5.0}

    def test_a_bad_value_is_refused_at_its_location(self) -> None:
        with pytest.raises(yaml.YAMLError, match=r"!duration: .*'5x'.*line 2"):
            load("ok: 1\na: !duration 5x\n")

    def test_a_negative_size_is_refused(self) -> None:
        with pytest.raises(yaml.YAMLError, match="!size"):
            load("a: !size -1\n")

    def test_config_keeps_the_kind_until_its_overrides_are_applied(self) -> None:
        data = load("a: !duration 2s\n", _keep_quantities=True)
        assert data == {"a": Quantity("duration", 2.0)}


class TestEnvChains:
    """``!env VAR !duration`` and ``!duration !env VAR``, and !env? the same."""

    ENV = {"T": "2m", "S": "1MB"}

    @pytest.mark.parametrize("text", ["a: !env T !duration\n", "a: !duration !env T\n"])
    def test_either_order_reads_the_variable(self, text: str) -> None:
        assert load(text, env_overrides=self.ENV) == {"a": 120.0}

    def test_a_size_from_the_environment(self) -> None:
        assert load("a: !env S !size\n", env_overrides=self.ENV) == {"a": 1048576}

    def test_a_default_is_read_as_the_kind(self) -> None:
        data = load("a: !env NOPE:1MB !size\n", env_overrides=self.ENV)
        assert data == {"a": 1048576}

    def test_an_optional_variable_left_unset_is_none(self) -> None:
        data = load("a: !env? NOPE !duration\n", env_overrides=self.ENV)
        assert data == {"a": None}

    def test_a_variable_not_of_the_kind_is_refused(self) -> None:
        with pytest.raises(yaml.YAMLError, match=r"!size: .*'2m'"):
            load("a: !env T !size\n", env_overrides=self.ENV)


class TestPlain:
    def test_a_mapping_keeps_its_class(self) -> None:
        data = DeepMergeDict({"a": Quantity("size", 8), "b": [Quantity("size", 1)]})
        result = plain(data)
        assert result is data
        assert result == {"a": 8, "b": [1]}

    def test_a_quantity_prints_as_its_number(self) -> None:
        assert str(Quantity("duration", 1.5)) == "1.5"
