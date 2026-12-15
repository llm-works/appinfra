# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A job's handle in a scheduler's own process: how it sends the outcome back
to the caller's process, on a mocked channel; no runtime."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from appinfra.runtime import ChanClosedError
from appinfra.runtime.scheduler.stub import OUTCOME, _Reports


def _reports(*raised: BaseException | None) -> tuple[_Reports, MagicMock]:
    """A handle of job 7 whose channel's post() raises each of *raised* in
    turn, None for a post that goes through."""
    back = MagicMock()
    back.post.side_effect = list(raised)
    return _Reports(back, 7), back


def _posted(back: MagicMock) -> list[Any]:
    return [c.args[0] for c in back.post.call_args_list]


class TestSettle:
    def test_an_outcome_is_posted_back(self) -> None:
        reports, back = _reports(None)
        reports.settle(42, None)
        assert _posted(back) == [(OUTCOME, 7, 42, None)]

    @pytest.mark.parametrize(
        "error",
        [TypeError("cannot pickle"), ChanClosedError("raised as it pickles")],
        ids=["type-error", "closed-error"],
    )
    def test_an_outcome_that_does_not_pickle_fails_the_job(
        self, error: Exception
    ) -> None:
        """Whatever the pickling raised: the caller's wait() raises why."""
        reports, back = _reports(error, None)
        reports.settle(object(), None)
        posted = _posted(back)
        assert len(posted) == 2
        _, jid, result, why = posted[1]
        assert (jid, result) == (7, None)
        assert isinstance(why, RuntimeError)
        assert "does not cross to its caller" in str(why)

    def test_an_ended_link_drops_it_without_raising(self) -> None:
        """The caller has ended the job already: the fallback meets the same end."""
        reports, _ = _reports(ChanClosedError("link closed"), ChanClosedError())
        reports.settle(42, None)  # raises nothing
