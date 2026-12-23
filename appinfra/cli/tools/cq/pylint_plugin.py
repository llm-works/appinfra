# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""
pylint plugin that turns off astroid's inference while building modules.

astroid infers ``obj`` for each ``obj.attr = value``, to record the attribute on what
it finds (``AstroidBuilder.delayed_assattr``), and the bases and decorators of each
class, to complete enums, dataclasses and others (``AstroidManager.visit_transforms``).
Inference imports whatever these come from, so one use of a large dependency makes
pylint build thousands of its modules. The duplicate-code check compares lines and
needs none of it, so ``cq dup`` loads this plugin. pylint registers plugins again in
each of its worker processes.
"""

from astroid.builder import AstroidBuilder
from astroid.manager import AstroidManager
from astroid.nodes import AssignAttr, Module
from pylint.lint import PyLinter


def _skip_assattr(self: AstroidBuilder, node: AssignAttr) -> None:
    """Leave the assigned attribute unrecorded."""


def _skip_transforms(self: AstroidManager, node: Module) -> Module:
    """Return the module as parsed."""
    return node


def register(linter: PyLinter) -> None:
    """Replace what astroid infers with; fail if astroid no longer has it."""
    for owner, name in (
        (AstroidBuilder, "delayed_assattr"),
        (AstroidManager, "visit_transforms"),
    ):
        if not hasattr(owner, name):
            raise RuntimeError(
                f"{owner.__module__}.{owner.__name__}.{name} is gone; "
                "cq dup's pylint plugin needs updating"
            )
    AstroidBuilder.delayed_assattr = _skip_assattr
    AstroidManager.visit_transforms = _skip_transforms
