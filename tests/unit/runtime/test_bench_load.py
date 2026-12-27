# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The link benchmark's Load: what it refuses."""

from __future__ import annotations

import pytest

from appinfra.runtime.bench import Load


@pytest.mark.parametrize(("holds", "tasks"), [(1, 0), (1, -1), (0, 1)])
def test_a_load_of_nothing_is_refused(holds: int, tasks: int) -> None:
    with pytest.raises(ValueError, match=f"at least 1, got {holds} and {tasks}"):
        Load(b"x", holds=holds, tasks=tasks)
