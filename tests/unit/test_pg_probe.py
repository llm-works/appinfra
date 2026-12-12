# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The test session creates its PG test database once, before any test."""

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from tests.helpers.pg import probe

SECTION = {
    "url": "postgresql://postgres:@127.0.0.1:25432/infra_test",
    "create_db": True,
}


@pytest.fixture
def pg() -> Iterator[MagicMock]:
    """PG as the probe helper builds it, over a config whose dbs.unittest is SECTION."""
    config = MagicMock()
    config.get.return_value = SECTION
    with (
        patch.object(probe, "_find_upwards", return_value="etc/infra.yaml"),
        patch.object(probe, "Config", return_value=config),
        patch.object(probe, "PG") as mocked,
    ):
        yield mocked


class TestEnsureTestDatabase:
    def test_it_builds_the_unittest_sections_pg_and_disposes_it(
        self, pg: MagicMock
    ) -> None:
        """PG creates a missing database as it is built, as its section says."""
        assert probe.ensure_test_database() is None
        assert pg.call_args.args[1] is SECTION
        pg.return_value.dispose.assert_called_once_with()

    def test_why_it_could_not_is_returned(self, pg: MagicMock) -> None:
        pg.side_effect = RuntimeError("permission denied")
        assert "permission denied" in (probe.ensure_test_database() or "")

    def test_without_an_infra_yaml_there_is_nothing_to_create(self) -> None:
        with patch.object(probe, "_find_upwards", return_value=None):
            assert probe.ensure_test_database() is None
