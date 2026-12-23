# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""check_pytest/pytest_gc_freeze.py: which process freezes the results of the tests."""

import gc
import importlib.util
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "appinfra" / "scripts"
_PLUGIN = _SCRIPTS / "check_pytest" / "pytest_gc_freeze.py"


def _load() -> ModuleType:
    """The plugin, which is no part of the package."""
    spec = importlib.util.spec_from_file_location("pytest_gc_freeze", _PLUGIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("on_workers", [True, False])
def test_the_results_are_frozen_after_a_run_on_workers_only(on_workers: bool) -> None:
    """A process that ran the tests itself still has their garbage to collect."""
    session = MagicMock()
    session.config.pluginmanager.hasplugin.side_effect = {"dsession": on_workers}.get
    loop = _load().pytest_runtestloop(session)
    with patch.object(gc, "freeze") as freeze:
        next(loop)
        assert not freeze.called  # the tests have yet to run
        with pytest.raises(StopIteration) as end:
            loop.send("result")
    assert end.value.value == "result"
    assert freeze.called is on_workers
