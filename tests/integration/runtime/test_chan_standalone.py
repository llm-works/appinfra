# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""chan/ is independent of the runtime around it: its modules import from the
package itself, from appinfra.log, and from nothing else of appinfra."""

from __future__ import annotations

import ast
from pathlib import Path

import appinfra.runtime.chan as chan_package

CHAN = Path(chan_package.__file__).parent


def _leaves(node: ast.AST) -> bool:
    """True for an import of appinfra from outside chan/, appinfra.log aside."""
    if isinstance(node, ast.ImportFrom) and node.level:
        module = node.module or ""
        if node.level == 1:
            return False  # the package itself
        return not (node.level == 3 and module.split(".")[0] == "log")
    names = (
        [node.module or ""]
        if isinstance(node, ast.ImportFrom)
        else [alias.name for alias in node.names]
        if isinstance(node, ast.Import)
        else []
    )
    return any(
        name.split(".")[0] == "appinfra"
        and not name.startswith(("appinfra.log", "appinfra.runtime.chan"))
        for name in names
    )


def test_no_module_of_chan_imports_from_outside_it() -> None:
    leaving = [
        f"{path.name}:{node.lineno}"
        for path in sorted(CHAN.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if _leaves(node)
    ]
    assert leaving == []
