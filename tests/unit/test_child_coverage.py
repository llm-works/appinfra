# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""tests/helpers/child_coverage.py: what the processes the tests start are to measure."""

import pytest
from coverage.config import CoverageConfig

from tests.helpers.child_coverage import PACKAGE, for_children


def _settings(source: list[str] | None) -> str:
    """Settings as coverage hands them to a new process."""
    config = CoverageConfig()
    config.set_option("run:source", source)
    config.set_option("run:omit", ["*/tests/*"])
    return config.serialize()


def test_the_package_is_named_by_include() -> None:
    """Fails once coverage changes what for_children() builds on, which then does nothing."""
    config = CoverageConfig.deserialize(for_children(_settings([PACKAGE])))
    assert config.get_option("run:source") is None
    assert config.get_option("run:include") == [f"{PACKAGE}/*"]
    assert config.get_option("run:omit") == ["*/tests/*"]


@pytest.mark.parametrize(
    "source",
    [None, ["appinfra.runtime"], [PACKAGE, "tests"]],
    ids=["none", "a module", "two"],
)
def test_another_source_is_left_as_it_is(source: list[str] | None) -> None:
    """Only the package's folder is known to select the same files by include."""
    settings = _settings(source)
    assert for_children(settings) == settings


def test_what_cannot_be_read_is_left_as_it_is() -> None:
    """A run with coverage goes on, only slower."""
    assert for_children("unreadable") == "unreadable"
