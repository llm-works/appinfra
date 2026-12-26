# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Pool: what it is made with."""

from __future__ import annotations

import pickle
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Pool, PoolFullError


class TestLimit:
    @pytest.mark.parametrize("limit", [2.5, True, "4"])
    def test_one_not_an_int_is_refused(self, limit: object) -> None:
        """A float would pass the range check and give a slot more than it says."""
        with pytest.raises(TypeError, match="limit must be an int"):
            Pool(MagicMock(), limit)  # type: ignore[arg-type]


class TestCapacity:
    @pytest.mark.parametrize("capacity", [2.5, True, "4"])
    def test_one_not_an_int_is_refused(self, capacity: object) -> None:
        with pytest.raises(TypeError, match="capacity must be an int"):
            Pool(MagicMock(), 1, capacity)  # type: ignore[arg-type]

    def test_one_below_zero_is_refused(self) -> None:
        with pytest.raises(ValueError, match="capacity must be 0 or more"):
            Pool(MagicMock(), 1, -1)

    def test_the_error_crosses_to_another_process(self) -> None:
        error = pickle.loads(pickle.dumps(PoolFullError("full")))
        assert isinstance(error, PoolFullError) and str(error) == "full"
