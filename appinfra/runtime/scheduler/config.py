# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Scheduler is configured with, in code or from the scheduler section
of a runtime's entry."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from typing import Any, get_type_hints

from ..config import _check_keys, _seconds
from ..core.task import TaskKind
from .policy import DEFAULT_POLICY, Policy

_KINDS = tuple(kind.value for kind in TaskKind)


@dataclass(frozen=True)
class Config:
    """A Scheduler's kind and policy; both have a default.

    Attributes:
        kind: What the scheduler's own task runs as.
        policy: What it decides by.
    """

    kind: TaskKind = TaskKind.LOOP
    policy: Policy = DEFAULT_POLICY

    def __post_init__(self) -> None:
        """TypeError for a kind that is not a TaskKind, or a policy not a Policy."""
        if not isinstance(self.kind, TaskKind):
            raise TypeError(f"kind must be a TaskKind, not {type(self.kind).__name__}")
        if not isinstance(self.policy, Policy):
            kind = type(self.policy).__name__
            raise TypeError(f"policy must be a Policy, not {kind}")

    @classmethod
    def from_config(
        cls, section: Mapping[str, Any], policy: Policy = DEFAULT_POLICY
    ) -> Config:
        """The config a section gives: ``kind`` (loop, thread or process), and
        *policy* with the section's values of its fields set on it. A policy of
        an application's own class keeps its class, its own fields read too; a
        float field takes seconds or a duration such as "2s".

        Raises:
            ValueError: If a key is unknown, or a value invalid.
        """
        known = {f.name for f in fields(policy)}
        _check_keys("runtime scheduler", section, known | {"kind"})
        kind = section.get("kind", TaskKind.LOOP.value)
        if kind not in _KINDS:
            raise ValueError(f"kind must be one of {list(_KINDS)}, not {kind!r}")
        values = _policy_values(policy, section, known)
        return cls(kind=TaskKind(kind), policy=_with(policy, values))


def _policy_values(
    policy: Policy, section: Mapping[str, Any], known: set[str]
) -> dict[str, Any]:
    """The values *section* gives *policy*'s fields; a float one in seconds."""
    hints = get_type_hints(type(policy))
    values = {name: section[name] for name in known if name in section}
    for name, value in values.items():
        if hints.get(name) is float:
            values[name] = _seconds(name, value)
    return values


def _with(policy: Policy, values: dict[str, Any]) -> Policy:
    """*policy* with *values* set; ValueError for one of the wrong type."""
    if not values:
        return policy
    try:
        return replace(policy, **values)
    except TypeError as e:  # a field's own check: a value read, not a call
        raise ValueError(str(e)) from e
