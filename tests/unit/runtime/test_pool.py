# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Pool: what it is made with."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.runtime import Pool


class TestLimit:
    @pytest.mark.parametrize("limit", [2.5, True, "4"])
    def test_one_not_an_int_is_refused(self, limit: object) -> None:
        """A float would pass the range check and give a slot more than it says."""
        with pytest.raises(TypeError, match="limit must be an int"):
            Pool(MagicMock(), limit)  # type: ignore[arg-type]
