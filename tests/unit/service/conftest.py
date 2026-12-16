# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A Book on a fake scope, for the Book's tests and its stop's."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.service.book import Book
from tests.helpers.book import FakeScope, respawn


@pytest.fixture
def scope() -> FakeScope:
    return FakeScope()


@pytest.fixture
def book(scope: FakeScope) -> Book:
    return Book(MagicMock(), scope, start_timeout=10.0, respawn=respawn(scope))  # type: ignore[arg-type]
