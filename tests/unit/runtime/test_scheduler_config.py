# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.SchedulerConfig: a Scheduler's kind and policy, in code or from a
runtime entry's scheduler section."""

from __future__ import annotations

import dataclasses
import typing

import pytest

from appinfra.runtime import SchedulerConfig, SchedulerPolicy, TaskKind


@dataclasses.dataclass(frozen=True)
class OwnPolicy(SchedulerPolicy):
    """An application's policy, with a field of its own."""

    burst: int = 1
    grace: float = 1.0


class TestSchedulerConfig:
    def test_the_defaults(self) -> None:
        config = SchedulerConfig()
        assert config.kind is TaskKind.LOOP
        assert config.policy == SchedulerPolicy()

    @pytest.mark.parametrize(
        ("field", "value"), [("kind", "thread"), ("policy", {"max_workers": 2})]
    )
    def test_a_field_of_the_wrong_type_is_refused(
        self, field: str, value: object
    ) -> None:
        with pytest.raises(TypeError, match=field):
            SchedulerConfig(**{field: value})  # type: ignore[arg-type]


class TestFromConfig:
    def test_an_empty_section_gives_the_defaults(self) -> None:
        assert SchedulerConfig.from_config({}) == SchedulerConfig()

    @pytest.mark.parametrize("kind", list(TaskKind))
    def test_the_kind_is_read_by_its_value(self, kind: TaskKind) -> None:
        assert SchedulerConfig.from_config({"kind": kind.value}).kind is kind

    @pytest.mark.parametrize("kind", list(TaskKind))
    def test_the_kind_is_read_as_a_member_too(self, kind: TaskKind) -> None:
        """A section made in code, as default_target takes a Target."""
        assert SchedulerConfig.from_config({"kind": kind}).kind is kind

    def test_the_policys_fields_are_read(self) -> None:
        section = {"max_workers": 4, "min_workers": 0, "idle_timeout": "1m30s"}
        policy = SchedulerConfig.from_config(section).policy
        assert (policy.max_workers, policy.min_workers) == (4, 0)
        assert policy.idle_timeout == 90.0

    def test_a_policy_of_the_apps_own_class_keeps_it(self) -> None:
        section = {"burst": 3, "grace": "500ms", "max_threads": 2}
        policy = SchedulerConfig.from_config(section, OwnPolicy()).policy
        assert policy == OwnPolicy(burst=3, grace=0.5, max_threads=2)

    def test_a_limit_may_be_none(self) -> None:
        """As YAML gives ``null``: no limit, over the given policy's."""
        section = {"max_threads": None}
        given = SchedulerPolicy(max_threads=2, max_coroutines=3)
        policy = SchedulerConfig.from_config(section, given).policy
        assert (policy.max_threads, policy.max_coroutines) == (None, 3)

    def test_a_policy_with_a_field_of_a_local_type_is_read(self) -> None:
        """Its annotations, strings that name a class only the function has,
        are never evaluated."""

        class Local:
            pass

        @dataclasses.dataclass(frozen=True)
        class LocalPolicy(SchedulerPolicy):
            tag: Local | None = None

        section = {"idle_timeout": "2s"}
        policy = SchedulerConfig.from_config(section, LocalPolicy()).policy
        assert policy == LocalPolicy(idle_timeout=2.0)

    @pytest.mark.parametrize(
        "annotation",
        [
            "float | None",
            float | None,
            "Optional[float]",
            "typing.Optional[float]",
            "Union[float, None]",
            "Union[None, float]",
            # Quoted as written, kept with its quotes under postponed annotations
            "'float | None'",
            '"Optional[float]"',
            "'float' | None",
            # The typing forms an application's own policy may still use
            typing.Optional[float],  # noqa: UP045
            typing.Union[float, None],  # noqa: UP007
        ],
    )
    @pytest.mark.parametrize(("value", "seconds"), [("2s", 2.0), (None, None)])
    def test_a_field_of_float_or_none_takes_a_duration(
        self, annotation: object, value: str | None, seconds: float | None
    ) -> None:
        """Its annotation the string a postponed one is, or the union itself."""
        policy_class = dataclasses.make_dataclass(
            "OptionalPolicy",
            [("grace", annotation, dataclasses.field(default=None))],
            bases=(SchedulerPolicy,),
            frozen=True,
        )
        section = {"grace": value}
        policy = SchedulerConfig.from_config(section, policy_class()).policy
        assert policy.grace == seconds  # type: ignore[attr-defined]

    @pytest.mark.parametrize("annotation", [float, "float", "'float'"])
    def test_a_float_field_refuses_none(self, annotation: object) -> None:
        """Only a field that admits None takes it."""
        policy_class = dataclasses.make_dataclass(
            "FloatPolicy",
            [("grace", annotation, dataclasses.field(default=1.0))],
            bases=(SchedulerPolicy,),
            frozen=True,
        )
        with pytest.raises(ValueError, match="grace"):
            SchedulerConfig.from_config({"grace": None}, policy_class())

    @pytest.mark.parametrize(
        "annotation",
        [
            "list[float]",
            "str | float",
            "Union[float, str]",
            "Optional[list[float]]",
            "Union[dict[str, float], None]",
            typing.Optional[str],  # noqa: UP045
        ],
    )
    def test_a_field_of_another_type_takes_the_value_as_given(
        self, annotation: str
    ) -> None:
        policy_class = dataclasses.make_dataclass(
            "OtherPolicy",
            [("other", annotation, dataclasses.field(default=None))],
            bases=(SchedulerPolicy,),
            frozen=True,
        )
        policy = SchedulerConfig.from_config({"other": "2s"}, policy_class()).policy
        assert policy.other == "2s"  # type: ignore[attr-defined]

    def test_a_policy_with_a_field_named_kind_is_refused(self) -> None:
        """The section's kind is the scheduler's: one key would set both."""

        @dataclasses.dataclass(frozen=True)
        class KindPolicy(SchedulerPolicy):
            kind: str = "fast"

        with pytest.raises(TypeError, match="field named kind"):
            SchedulerConfig.from_config({}, KindPolicy())

    def test_the_policy_given_keeps_what_the_section_leaves_out(self) -> None:
        given = SchedulerPolicy(max_workers=6, max_coroutines=10)
        policy = SchedulerConfig.from_config({"max_workers": 2}, given).policy
        assert policy == SchedulerPolicy(max_workers=2, max_coroutines=10)

    @pytest.mark.parametrize(
        ("section", "match"),
        [
            ({"max_worker": 2}, "unknown runtime scheduler keys"),
            ({"kind": "fiber"}, "kind must be one of"),
            ({"max_workers": "4"}, "max_workers must be an int"),
            ({"max_workers": 0}, "max_workers must be 1 or more"),
            ({"idle_timeout": "soon"}, "idle_timeout"),
            ({"burst": 1}, "unknown runtime scheduler keys"),
        ],
    )
    def test_a_bad_section_is_refused(
        self, section: dict[str, object], match: str
    ) -> None:
        with pytest.raises(ValueError, match=match):
            SchedulerConfig.from_config(section)
