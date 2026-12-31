# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""chan/ is independent of the runtime around it: its modules import from the
package itself, from appinfra.log and appinfra.stop, and from nothing else of
appinfra."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import appinfra.runtime.chan as chan_package

CHAN = Path(chan_package.__file__).parent


def _leaves(node: ast.AST) -> bool:
    """True for an import of appinfra from outside chan/, but for appinfra.log and
    appinfra.stop."""
    if isinstance(node, ast.ImportFrom) and node.level:
        module = node.module or ""
        if node.level == 1:
            return False  # the package itself
        return not (node.level == 3 and module.split(".")[0] in ("log", "stop"))
    names = (
        [node.module or ""]
        if isinstance(node, ast.ImportFrom)
        else [alias.name for alias in node.names]
        if isinstance(node, ast.Import)
        else []
    )
    return any(
        name.split(".")[0] == "appinfra"
        and not any(
            name == allowed or name.startswith(allowed + ".")
            for allowed in ("appinfra.log", "appinfra.stop", "appinfra.runtime.chan")
        )
        for name in names
    )


@pytest.mark.parametrize(
    ("source", "leaves"),
    [
        ("import appinfra.runtime.chan_extra", True),
        ("from appinfra.log_extra import x", True),
        ("import appinfra.runtime.chan.codec", False),
        ("from appinfra.log import Logger", False),
    ],
)
def test_an_allowed_package_is_matched_whole(source: str, leaves: bool) -> None:
    (node,) = ast.parse(source).body
    assert _leaves(node) is leaves


def test_no_module_of_chan_imports_from_outside_it() -> None:
    leaving = [
        f"{path.name}:{node.lineno}"
        for path in sorted(CHAN.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if _leaves(node)
    ]
    assert leaving == []
