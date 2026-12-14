# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A task's end as it is sent to another process."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import TaskDone
from appinfra.runtime.core.ends import _snapshot, note_trace


def test_a_trace_its_error_takes_no_note_of_is_logged_with_why() -> None:
    """Its __notes__ is no list: the warning names the task and the error
    add_note() raised; the note comes back all the same."""
    lg, error = MagicMock(), ValueError("boom")
    error.__notes__ = ("set by hand",)  # type: ignore[assignment]
    note = note_trace(lg, error, 7, "the process of task 7", "a trace")
    assert note == "Traceback in the process of task 7:\na trace"
    extra = lg.warning.call_args.kwargs["extra"]
    assert extra["task_id"] == 7
    assert isinstance(extra["exception"], TypeError)
    assert extra["traceback"] == note  # its one copy


@pytest.mark.parametrize("result", ["late", lambda: None])  # the second unpicklable
@pytest.mark.parametrize("overdue", [None, 2.5])
def test_an_end_that_crosses_keeps_how_overdue_it_is(
    result: Any, overdue: float | None
) -> None:
    end = _snapshot(TaskDone(1, "job", result, None, overdue))
    assert (end.task_id, end.name, end.overdue) == (1, "job", overdue)
