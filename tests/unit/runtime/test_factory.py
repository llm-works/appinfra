# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Factory: runtimes, their Schedulers and Pools by name, from a
config's runtime section."""

from __future__ import annotations

import dataclasses
from unittest.mock import MagicMock

import pytest

from appinfra.dot_dict import DotDict
from appinfra.log import LogConfig, Logger, LoggerFactory
from appinfra.runtime import (
    Config,
    Factory,
    InboxConfig,
    Runtime,
    SchedulerConfig,
    SchedulerPolicy,
    Target,
    TaskKind,
)

# An app config's runtime section, as Factory takes it
RUNTIMES = DotDict(
    {
        "runtime": {
            "default": {"process": {"method": "forkserver"}},
            "compute": {
                "process": {"method": "spawn"},
                "stop_timeout": "30s",
                "scheduler": {"kind": "thread", "max_workers": 3},
                "pool": {"limit": 4},
                "inbox": {"max_unread": None, "response_timeout": "2m"},
            },
            "io": {"default_target": "local"},
        }
    }
).runtime

# The config of a Factory's runtime whose entry sets nothing
FACTORYS = Config(default_target=Target.SCHED)


def app_lg() -> Logger:
    return LoggerFactory.create("/app", LogConfig.from_params(level="warning"))


class TestRuntimeConfig:
    def test_a_runtime_by_name_from_its_section(self) -> None:
        config = Factory(MagicMock(), RUNTIMES).runtime_config("compute")
        assert config.process.method == "spawn"
        assert config.stop_timeout == 30.0

    def test_its_default_target_is_sched_unless_its_entry_sets_one(self) -> None:
        factory = Factory(MagicMock(), RUNTIMES)
        assert factory.runtime_config("compute").default_target is Target.SCHED
        assert factory.runtime_config("io").default_target is Target.LOCAL

    def test_a_plain_dict_is_a_section(self) -> None:
        factory = Factory(MagicMock(), {"compute": {"stop_timeout": "30s"}})
        assert factory.runtime_config("compute").stop_timeout == 30.0

    def test_the_name_defaults_to_default(self) -> None:
        factory = Factory(MagicMock(), {"default": {"stop_timeout": 7}})
        assert factory.runtime_config().stop_timeout == 7.0

    def test_without_a_section_the_default_has_the_defaults(self) -> None:
        assert Factory(MagicMock()).runtime_config() == FACTORYS

    def test_a_section_without_the_default_still_gives_it(self) -> None:
        assert Factory(MagicMock(), {"compute": {}}).runtime_config() == FACTORYS

    def test_an_unknown_name_is_refused_with_the_known_ones(self) -> None:
        with pytest.raises(KeyError, match="'compute', 'default', 'io'"):
            Factory(MagicMock(), RUNTIMES).runtime_config("comptue")

    def test_a_named_runtime_must_be_declared(self) -> None:
        with pytest.raises(KeyError, match="no runtime 'compute'"):
            Factory(MagicMock()).runtime_config("compute")

    def test_an_unknown_key_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown runtime keys"):
            Factory(MagicMock(), {"x": {"schedular": {}}}).runtime_config("x")


class TestSchedulerConfig:
    def test_it_is_read_from_the_entrys_scheduler_section(self) -> None:
        config = Factory(MagicMock(), RUNTIMES).scheduler_config("compute")
        assert config.kind is TaskKind.THREAD
        assert config.policy.max_workers == 3

    def test_without_a_section_it_has_the_defaults(self) -> None:
        assert Factory(MagicMock()).scheduler_config() == SchedulerConfig()

    def test_the_section_is_set_on_the_policy_given(self) -> None:
        given = SchedulerPolicy(max_workers=5, max_threads=2)
        config = Factory(MagicMock(), RUNTIMES).scheduler_config("compute", given)
        assert config.policy == dataclasses.replace(given, max_workers=3)


class TestRuntime:
    def test_it_is_configured_as_its_entry_says(self) -> None:
        rt = Factory(app_lg(), RUNTIMES).runtime("compute")
        assert isinstance(rt, Runtime)
        assert rt.config == Factory(MagicMock(), RUNTIMES).runtime_config("compute")
        assert rt.spawner is None  # made as it starts

    @pytest.mark.parametrize(
        ("name", "topic"),
        [("default", "/app/runtime"), ("compute", "/app/runtime/compute")],
    )
    def test_it_logs_under_its_own_topic(self, name: str, topic: str) -> None:
        assert Factory(app_lg(), RUNTIMES).runtime(name).lg.name == topic

    def test_a_bad_scheduler_section_is_refused_before_it_starts(self) -> None:
        section = {"default": {"scheduler": {"kind": "fiber"}}}
        with pytest.raises(ValueError, match="kind must be one of"):
            Factory(MagicMock(), section).runtime()


class TestPool:
    def test_its_limit_is_its_entrys(self) -> None:
        spawner = MagicMock()
        pool = Factory(MagicMock(), RUNTIMES).pool(spawner, "compute")
        assert pool._spawner is spawner and pool._free == 4
        assert pool._capacity is None

    @pytest.mark.parametrize("capacity", [100, 0, None])
    def test_its_capacity_is_its_entrys(self, capacity: int | None) -> None:
        section = {"x": {"pool": {"limit": 4, "capacity": capacity}}}
        pool = Factory(MagicMock(), section).pool(MagicMock(), "x")
        assert pool._capacity == capacity

    def test_an_entry_without_a_limit_is_refused(self) -> None:
        with pytest.raises(KeyError, match="no pool limit"):
            Factory(MagicMock(), {"x": {"pool": {}}}).pool(MagicMock(), "x")

    @pytest.mark.parametrize(
        "section",
        [
            {"limit": "4"},
            {"limit": True},
            {"max": 4},
            {"limit": 4, "capacity": "9"},
            {"limit": 4, "capacity": -1},
        ],
    )
    def test_a_bad_section_is_refused(self, section: dict[str, object]) -> None:
        factory = Factory(MagicMock(), {"x": {"pool": section}})
        with pytest.raises(ValueError, match="pool"):
            factory.pool(MagicMock(), "x")


class TestInbox:
    def test_its_limits_are_its_entrys(self) -> None:
        inbox = Factory(MagicMock(), RUNTIMES).inbox("compute", key=str)
        expected = InboxConfig(max_unread=None, response_timeout=120.0)
        assert inbox.client().config == expected and inbox._key is str

    def test_without_a_section_it_has_the_defaults(self) -> None:
        assert Factory(MagicMock(), RUNTIMES).inbox_config() == InboxConfig()

    @pytest.mark.parametrize(
        "section",
        [{"unread": 1}, {"max_unread": "16MB"}, {"response_timeout": "soon"}],
    )
    def test_a_bad_section_is_refused(self, section: dict[str, object]) -> None:
        with pytest.raises(ValueError, match="unread|response_timeout"):
            Factory(MagicMock(), {"x": {"inbox": section}}).inbox("x")


def read(factory: Factory, what: str) -> object:
    """What *factory* makes of its entry "x": the config, or the pool."""
    if what == "pool":
        return factory.pool(MagicMock(), "x")
    return getattr(factory, f"{what}_config")("x")


class TestNotAMapping:
    @pytest.mark.parametrize(
        ("entry", "what"),
        [
            (5, "runtime"),
            ({"process": []}, "runtime"),
            ({"scheduler": "thread"}, "scheduler"),
            ({"scheduler": 0}, "scheduler"),
            ({"pool": 16}, "pool"),
            ({"inbox": 16}, "inbox"),
        ],
    )
    def test_it_is_refused(self, entry: object, what: str) -> None:
        with pytest.raises(ValueError, match="must be a mapping"):
            read(Factory(MagicMock(), {"x": entry}), what)

    @pytest.mark.parametrize("section", ["compute", None, ["default"]])
    def test_the_section_is_refused(self, section: object) -> None:
        with pytest.raises(ValueError, match="must be a mapping"):
            Factory(MagicMock(), section)  # type: ignore[arg-type]

    @pytest.mark.parametrize("what", ["runtime", "scheduler", "inbox"])
    def test_none_is_an_empty_one(self, what: str) -> None:
        """A key with no value in YAML."""
        entries = {"x": {"process": None, "scheduler": None, "inbox": None}}
        assert read(Factory(MagicMock(), entries), what) == read(
            Factory(MagicMock(), {"x": None}), what
        )
