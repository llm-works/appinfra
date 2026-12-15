# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A ServiceTask that is not a service's: one a service's run spawned
through this_task(), which the Services scope makes a ServiceTask too."""

import asyncio
from types import SimpleNamespace

import pytest

from appinfra.service import ServiceTask


def made_by_its_scope() -> ServiceTask:
    """A ServiceTask as a Scope makes one: no __init__, fields at defaults."""
    task = object.__new__(ServiceTask)
    task._t = SimpleNamespace(id=7)  # type: ignore[assignment]  # as _become() sets it
    return task


def test_waiting_for_one_not_a_service_is_refused() -> None:
    with pytest.raises(TypeError, match="task 7 is not a service"):
        made_by_its_scope().wait_ready(0)


def test_awaiting_one_not_a_service_is_refused() -> None:
    with pytest.raises(TypeError, match="task 7 is not a service"):
        asyncio.run(made_by_its_scope().await_ready())
