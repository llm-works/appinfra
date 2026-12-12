# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The test session creates its PG test database once, before any test."""

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from tests.helpers.pg import probe

URL = "postgresql://postgres:@127.0.0.1:25432/infra_test"


@pytest.fixture
def utils() -> Iterator[MagicMock]:
    """sqlalchemy_utils as the probe helper calls it."""
    with patch.object(probe, "sqlalchemy_utils") as mocked:
        yield mocked


class TestCreateIfMissing:
    def test_a_missing_database_is_created(self, utils: MagicMock) -> None:
        utils.database_exists.return_value = False
        probe.create_if_missing(URL)
        utils.create_database.assert_called_once_with(URL)

    def test_one_that_exists_is_left_alone(self, utils: MagicMock) -> None:
        utils.database_exists.return_value = True
        probe.create_if_missing(URL)
        utils.create_database.assert_not_called()

    def test_one_made_meanwhile_by_another_session_is_no_failure(
        self, utils: MagicMock
    ) -> None:
        utils.database_exists.side_effect = [False, True]
        utils.create_database.side_effect = RuntimeError("already exists")
        probe.create_if_missing(URL)

    def test_a_create_that_fails_raises(self, utils: MagicMock) -> None:
        utils.database_exists.return_value = False
        utils.create_database.side_effect = RuntimeError("permission denied")
        with pytest.raises(RuntimeError, match="permission denied"):
            probe.create_if_missing(URL)
