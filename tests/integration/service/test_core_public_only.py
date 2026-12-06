# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""appinfra.service uses appinfra.runtime through its exported names only."""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
from types import ModuleType

import pytest

import appinfra.service as core

_SELF = ("self", "cls")


# Measures services with appinfra.runtime.bench's tools: not part of the core
_NOT_CORE = {"appinfra.service.bench"}

# The package's own: what makes a Handle, for its two spawn()s, as Task._of()
# is the runtime's
_OWN = {"Handle._of"}


def _modules() -> list[ModuleType]:
    """appinfra.service and each of its modules."""
    names = pkgutil.iter_modules(core.__path__, core.__name__ + ".")
    found = (info.name for info in names if info.name not in _NOT_CORE)
    return [core, *(importlib.import_module(name) for name in found)]


def _below_runtime(node: ast.ImportFrom, package: str) -> bool:
    """True for an import from a module below appinfra.runtime."""
    depth = package.count(".") + 2 - node.level  # from . keeps the whole package
    base = package.split(".")[:depth] if node.level else []
    target = ".".join([*base, *(node.module or "").split(".")]).strip(".")
    return target.startswith("appinfra.runtime.")


def _private_reach(node: ast.Attribute) -> bool:
    """True for ``x._name`` where x is not self or cls (dunders and the
    package's own excepted)."""
    name = node.attr
    if not name.startswith("_") or (name.startswith("__") and name.endswith("__")):
        return False
    if ast.unparse(node) in _OWN:
        return False
    return not (isinstance(node.value, ast.Name) and node.value.id in _SELF)


@pytest.mark.parametrize("module", _modules(), ids=lambda m: m.__name__)
def test_only_the_public_runtime_api(module: ModuleType) -> None:
    """No import below appinfra.runtime, no underscore member reached through
    anything but self or cls."""
    tree = ast.parse(inspect.getsource(module))
    package = module.__name__ if hasattr(module, "__path__") else module.__package__
    found = [
        f"{module.__name__}:{node.lineno}: {ast.unparse(node)}"
        for node in ast.walk(tree)
        if (isinstance(node, ast.ImportFrom) and _below_runtime(node, package or ""))
        or (isinstance(node, ast.Attribute) and _private_reach(node))
    ]
    assert found == []
