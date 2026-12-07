# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task's end as it is sent to another process."""

from __future__ import annotations

from typing import Any

import pytest

from appinfra.runtime import TaskDone
from appinfra.runtime.core.ends import _snapshot


@pytest.mark.parametrize("result", ["late", lambda: None])  # the second unpicklable
@pytest.mark.parametrize("overdue", [None, 2.5])
def test_an_end_that_crosses_keeps_how_overdue_it_is(
    result: Any, overdue: float | None
) -> None:
    end = _snapshot(TaskDone(1, "job", result, None, overdue))
    assert (end.task_id, end.name, end.overdue) == (1, "job", overdue)
