# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for the pylint plugin cq dup loads."""

from pathlib import Path
from unittest.mock import MagicMock

import astroid
import pytest
from astroid.builder import AstroidBuilder
from astroid.manager import AstroidManager

from appinfra.cli.tools.cq.pylint_plugin import register

# What astroid infers with, and code that makes it do so on something from {mod}
HOOKS = {
    "delayed_assattr": (AstroidBuilder, "obj = {mod}.C()\nobj.x = 1\n"),
    "visit_transforms": (AstroidManager, "class D({mod}.C):\n    pass\n"),
}


@pytest.fixture
def restored_astroid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo at the end whatever register() replaced, in a test that fails too."""
    for name, (owner, _) in HOOKS.items():
        monkeypatch.setattr(owner, name, getattr(owner, name))


def _built_after_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: str, code: str
) -> bool:
    """Parse code that uses mod; report whether mod got built."""
    (tmp_path / f"{mod}.py").write_text("class C:\n    pass\n")
    monkeypatch.syspath_prepend(tmp_path)
    cache = AstroidManager().astroid_cache
    try:
        astroid.parse(f"import {mod}\n\n{code.format(mod=mod)}")
        return mod in cache
    finally:
        cache.pop(mod, None)


@pytest.mark.integration
@pytest.mark.parametrize("hook", HOOKS)
class TestPylintPlugin:
    """register() turns off astroid's inference."""

    def test_inference_builds_the_module_without_plugin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook: str
    ):
        code = HOOKS[hook][1]
        assert _built_after_parse(tmp_path, monkeypatch, f"cq_plain_{hook}", code)

    @pytest.mark.usefixtures("restored_astroid")
    def test_the_plugin_leaves_the_module_unbuilt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook: str
    ):
        register(MagicMock())
        code = HOOKS[hook][1]
        assert not _built_after_parse(tmp_path, monkeypatch, f"cq_skip_{hook}", code)

    @pytest.mark.unit
    @pytest.mark.usefixtures("restored_astroid")
    def test_fails_when_astroid_lacks_the_method(
        self, monkeypatch: pytest.MonkeyPatch, hook: str
    ):
        """And replaces nothing."""
        monkeypatch.delattr(HOOKS[hook][0], hook)
        before = [getattr(owner, name, None) for name, (owner, _) in HOOKS.items()]
        with pytest.raises(RuntimeError, match=hook):
            register(MagicMock())
        after = [getattr(owner, name, None) for name, (owner, _) in HOOKS.items()]
        assert after == before
