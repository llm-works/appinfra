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
def lg() -> MagicMock:
    return MagicMock()


@pytest.fixture
def book(lg: MagicMock, scope: FakeScope) -> Book:
    return Book(lg, scope, respawn=respawn(scope))  # type: ignore[arg-type]
