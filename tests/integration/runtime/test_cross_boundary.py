# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""core/cross/ has one surface each way: the rest of appinfra imports only the
public names of appinfra.runtime.core.cross, and cross/ imports from core/ only
the task model it builds on, and from chan/ only public names. Control frames
go out only through its senders typed by direction."""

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

# The modules of cross/, by name as stored: an exists() check matches any case on macOS
CROSS_MODULES = frozenset(p.stem for p in CROSS.glob("*.py"))

# A Chan's hooks for its own package: a value offered or fed past a waiter
CHAN_HOOKS = frozenset({"_offer", "_feed", "_undeliverable"})

# The modules of core/ that cross/ builds on
TASK_MODEL = frozenset(
    {
        "args",
        "callables",
        "cancel.timeout",
        "delivery",
        "ends",
        "kind",
        "sent",
        "task",
    }
)

# controls.py's senders typed by direction: Crossing.send, _to_parent
TYPED_SENDERS = frozenset({"Crossing.send", "_to_parent"})

# A raw send in Crossing.send, for the self-tests
_IN_CROSSING = "class Crossing:\n    def send(self, f):\n        e.send_control(f)\n"
CHAN_DIR = ROOT / "runtime" / "chan"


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
    return name is not None and (name.startswith("_") or name in CROSS_MODULES)


def _reaches(module: str) -> bool:
    """True for an import, from cross/, of core/ beyond its task model."""
    if not module.startswith(CORE_NAME + ".") or module.startswith(CROSS_NAME):
        return False
    return module.removeprefix(CORE_NAME + ".") not in TASK_MODEL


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
        (CROSS_NAME, "Handles", False),
        (CROSS_NAME, "Joined", False),  # a class, whatever the filesystem's case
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
        (f"{CORE_NAME}.cancel.timeout", False),
        (f"{CORE_NAME}.cancel.node", True),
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


def _raw_sends(source: str, typed: frozenset[str]) -> list[int]:
    """Lines of *source* that call send_control outside the functions whose
    qualified names (Class.method) are *typed*."""
    lines: list[int] = []
    _walk_sends(ast.parse(source), "", typed, lines)
    return sorted(lines)


def _walk_sends(
    node: ast.AST, scope: str, typed: frozenset[str], lines: list[int]
) -> None:
    """Add to *lines* each send_control under *node*, in *scope*, outside *typed*."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = f"{scope}.{child.name}" if scope else child.name
            if name not in typed:
                _walk_sends(child, name, typed, lines)
        elif isinstance(child, ast.Attribute) and child.attr == "send_control":
            lines.append(child.lineno)
            _walk_sends(child, scope, typed, lines)
        else:
            _walk_sends(child, scope, typed, lines)


@pytest.mark.parametrize(
    ("source", "typed", "lines"),
    [
        (_IN_CROSSING, TYPED_SENDERS, []),
        ("def _to_parent(e, f):\n    e.send_control(f)\n", TYPED_SENDERS, []),
        ("def stop():\n    e.send_control(f)\n", TYPED_SENDERS, [2]),
        ("e.send_control(f)\n", TYPED_SENDERS, [1]),
        (_IN_CROSSING, frozenset(), [3]),
        (_IN_CROSSING.replace("Crossing", "Other"), TYPED_SENDERS, [3]),
        ("def send(f):\n    e.send_control(f)\n", TYPED_SENDERS, [2]),
    ],
)
def test_a_raw_send_is_told_by_its_function(
    source: str, typed: frozenset[str], lines: list[int]
) -> None:
    assert _raw_sends(source, typed) == lines


def test_control_frames_are_sent_only_through_the_typed_senders() -> None:
    """Crossing.send takes only frames to the child, _to_parent only frames to
    the parent: a raw send_control would pass either way."""
    raw = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in sorted((ROOT / "runtime").rglob("*.py"))
        if CHAN_DIR not in path.parents
        for line in _raw_sends(
            path.read_text(),
            TYPED_SENDERS if path == CROSS / "controls.py" else frozenset(),
        )
    ]
    assert raw == []


def test_cross_imports_from_core_only_the_task_model() -> None:
    reaching = [
        f"{path.name}:{line}"
        for path in sorted(CROSS.glob("*.py"))
        for line, module, _ in _imports(path)
        if _reaches(module)
    ]
    assert reaching == []
