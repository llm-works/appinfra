# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""core/cross/ has one surface each way: the rest of appinfra imports only the
public names of appinfra.runtime.core.cross, and cross/ imports from core/ only
the task model it builds on, and from chan/ only public names."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import appinfra
import appinfra.runtime.core.cross as cross_package

ROOT = Path(appinfra.__file__).parent
CROSS = Path(cross_package.__file__).parent
CROSS_NAME = "appinfra.runtime.core.cross"
CORE_NAME = "appinfra.runtime.core"
CHAN_NAME = "appinfra.runtime.chan"

# A Chan's hooks for its own package: a value offered or fed past a waiter
CHAN_HOOKS = frozenset({"_offer", "_feed", "_undeliverable"})

# The modules of core/ that cross/ builds on
TASK_MODEL = frozenset({"args", "delivery", "ends", "sent", "task"})


def _imported(node: ast.AST, package: str) -> list[tuple[str, str | None]]:
    """What *node*, in a module of *package*, imports: (module, name) pairs,
    the module absolute; name None for a plain import."""
    if isinstance(node, ast.Import):
        return [(alias.name, None) for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    module = node.module or ""
    if node.level:
        parts = package.split(".")
        base = ".".join(parts[: len(parts) - node.level + 1])
        module = f"{base}.{module}" if module else base
    return [(module, alias.name) for alias in node.names]


def _enters(module: str, name: str | None) -> bool:
    """True for an import, from outside cross/, past its public names."""
    if module.startswith(CROSS_NAME + "."):
        return True
    if module == CORE_NAME and name == "cross":
        return False
    if module != CROSS_NAME:
        return False
    return name is not None and (
        name.startswith("_") or (CROSS / f"{name}.py").exists()
    )


def _reaches(module: str) -> bool:
    """True for an import, from cross/, of core/ beyond its task model."""
    if not module.startswith(CORE_NAME + ".") or module.startswith(CROSS_NAME):
        return False
    return module.removeprefix(CORE_NAME + ".").split(".")[0] not in TASK_MODEL


def _package_of(path: Path) -> str:
    """The dotted package *path*, a module of appinfra, belongs to."""
    parts = path.relative_to(ROOT.parent).with_suffix("").parts
    return ".".join(parts if path.name == "__init__.py" else parts[:-1])


def _imports(path: Path) -> list[tuple[int, str, str | None]]:
    """Every import in *path*: line, module, name."""
    package = _package_of(path)
    return [
        (node.lineno, module, name)
        for node in ast.walk(ast.parse(path.read_text()))
        for module, name in _imported(node, package)
    ]


@pytest.mark.parametrize(
    ("module", "name", "enters"),
    [
        (CROSS_NAME, "RemoteTasks", False),
        (CROSS_NAME, "_Child", True),
        (CROSS_NAME, "controls", True),
        (f"{CROSS_NAME}.remote", "serve", True),
        (f"{CROSS_NAME}.remote", None, True),
        (CORE_NAME, "cross", False),
        (f"{CORE_NAME}.crossed", "x", False),
    ],
)
def test_entering_is_told_by_module_and_name(
    module: str, name: str | None, enters: bool
) -> None:
    assert _enters(module, name) is enters


@pytest.mark.parametrize(
    ("module", "reaches"),
    [
        (f"{CORE_NAME}.task", False),
        (f"{CORE_NAME}.ends", False),
        (f"{CORE_NAME}.runtime", True),
        (f"{CORE_NAME}.tasks", True),
        (f"{CROSS_NAME}.controls", False),
        ("appinfra.runtime.chan", False),
    ],
)
def test_reaching_is_told_by_module_whole(module: str, reaches: bool) -> None:
    assert _reaches(module) is reaches


def test_nothing_outside_cross_imports_past_its_public_names() -> None:
    entering = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in sorted(ROOT.rglob("*.py"))
        if CROSS not in path.parents
        for line, module, name in _imports(path)
        if _enters(module, name)
    ]
    assert entering == []


def test_cross_imports_no_private_name_of_chan() -> None:
    """It builds on chan's link and its public names: a Chan is payload, never
    its transport."""
    private = [
        f"{path.name}:{line}"
        for path in sorted(CROSS.glob("*.py"))
        for line, module, name in _imports(path)
        if module.startswith(CHAN_NAME) and name is not None and name.startswith("_")
    ]
    assert private == []


def test_cross_calls_no_hook_of_a_chan() -> None:
    """Chan's own hooks, what made Chans the runtime's event queues."""
    calls = [
        f"{path.name}:{node.lineno}"
        for path in sorted(CROSS.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Attribute) and node.attr in CHAN_HOOKS
    ]
    assert calls == []


def test_cross_imports_from_core_only_the_task_model() -> None:
    reaching = [
        f"{path.name}:{line}"
        for path in sorted(CROSS.glob("*.py"))
        for line, module, _ in _imports(path)
        if _reaches(module)
    ]
    assert reaching == []
