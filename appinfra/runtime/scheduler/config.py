# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a Scheduler is configured with, in code or from the scheduler section
of a runtime's entry."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from types import NoneType, UnionType
from typing import Any, get_args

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
        field annotated float, or float | None, takes seconds or a duration
        such as "2s".

        Raises:
            ValueError: If a key is unknown, or a value invalid.
            TypeError: If *policy* has a field named kind, the section's key
                for the scheduler's own.
        """
        known = {f.name for f in fields(policy)}
        if "kind" in known:
            raise TypeError(
                f"{type(policy).__name__} has a field named kind, which the "
                "scheduler section keeps for the scheduler's kind"
            )
        _check_keys("runtime scheduler", section, known | {"kind"})
        kind = _kind(section.get("kind", TaskKind.LOOP))
        values = _policy_values(policy, section, known)
        return cls(kind=kind, policy=_with(policy, values))


def _kind(value: Any) -> TaskKind:
    """*value*, a TaskKind or its value, as that TaskKind."""
    try:
        return TaskKind(value)
    except ValueError:
        raise ValueError(f"kind must be one of {list(_KINDS)}, not {value!r}") from None


def _policy_values(
    policy: Policy, section: Mapping[str, Any], known: set[str]
) -> dict[str, Any]:
    """The values *section* gives *policy*'s fields; a float one in seconds."""
    floats = {f.name for f in fields(policy) if _takes_seconds(f.type)}
    values = {name: section[name] for name in known if name in section}
    for name, value in values.items():
        if name in floats and value is not None:
            values[name] = _seconds(name, value)
    return values


def _takes_seconds(annotation: Any) -> bool:
    """Whether a field annotated *annotation* is float, or float | None."""
    # The annotation as written, never evaluated: a string under postponed
    # annotations may name a type its module's globals do not have
    if isinstance(annotation, str):
        members = {part.strip() for part in annotation.split("|")}
        return "float" in members and members <= {"float", "None"}
    types = set(get_args(annotation)) if isinstance(annotation, UnionType) else set()
    return annotation is float or (float in types and types <= {float, NoneType})


def _with(policy: Policy, values: dict[str, Any]) -> Policy:
    """*policy* with *values* set; ValueError for one of the wrong type."""
    if not values:
        return policy
    try:
        return replace(policy, **values)
    except TypeError as e:  # a field's own check: a value read, not a call
        raise ValueError(str(e)) from e
