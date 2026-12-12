# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Config: what a runtime is configured with, from code or from a config
section; runtime.Factory: runtimes by name from a config's runtime section."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from appinfra.dot_dict import DotDict
from appinfra.log import LogConfig, LoggerFactory
from appinfra.runtime import Config, Factory, ProcessConfig, Runtime, Target


class TestConfig:
    def test_the_defaults(self) -> None:
        config = Config()
        assert config.process.method == "forkserver"
        assert config.stop_timeout == 5.0
        assert config.kill_timeout == 1.0
        assert config.default_target is Target.LOCAL

    def test_a_default_target_must_be_a_target(self) -> None:
        """Its value is read as one from a section alone."""
        with pytest.raises(TypeError, match="default_target must be a Target, not str"):
            Config(default_target="local")  # type: ignore[arg-type]

    def test_sched_by_default_needs_the_runtimes_spawner(self) -> None:
        config = Config(default_target=Target.SCHED)
        with pytest.raises(ValueError, match="spawner"):
            Runtime(MagicMock(), config)
        Runtime(MagicMock(), config, spawner=MagicMock())  # not started

    def test_a_sched_spawn_is_refused_without_the_runtimes_spawner(self) -> None:
        """Before anything else is checked: the runtime is not even started."""
        with pytest.raises(ValueError, match="SCHED task needs the runtime's spawner"):
            Runtime(MagicMock()).spawn(abs, 1, target=Target.SCHED)

    def test_no_kill_timeout_is_allowed(self) -> None:
        """A task its hard stop did not end at once is lost then."""
        assert Config(kill_timeout=0).kill_timeout == 0

    @pytest.mark.parametrize("bad", [-1.0, float("inf"), True])
    def test_a_kill_timeout_must_be_finite_and_not_negative(self, bad: float) -> None:
        with pytest.raises(ValueError, match="kill_timeout"):
            Config(kill_timeout=bad)

    def test_fork_is_refused_for_the_runtimes_threads(self) -> None:
        with pytest.raises(ValueError, match="threads"):
            ProcessConfig(method="fork")

    def test_an_unknown_method_is_refused(self) -> None:
        with pytest.raises(ValueError, match="'thread'"):
            ProcessConfig(method="thread")

    @pytest.mark.parametrize("bad", [0, -1.0, float("inf")])
    def test_seconds_must_be_positive_and_finite(self, bad: float) -> None:
        with pytest.raises(ValueError, match="stop_timeout"):
            Config(stop_timeout=bad)


class TestFromConfig:
    def test_an_empty_section_is_the_defaults(self) -> None:
        assert Config.from_config({}) == Config()

    def test_durations_as_strings_or_seconds(self) -> None:
        config = Config.from_config(
            {"process": {"method": "spawn"}, "stop_timeout": "500ms"}
        )
        assert config == Config(process=ProcessConfig(method="spawn"), stop_timeout=0.5)
        assert Config.from_config({"stop_timeout": 12}).stop_timeout == 12.0

    def test_the_kill_timeout_is_read_from_the_section(self) -> None:
        config = Config.from_config({"kill_timeout": "250ms", "stop_timeout": 2})
        assert config == Config(stop_timeout=2.0, kill_timeout=0.25)
        assert Config.from_config({"kill_timeout": 0}).kill_timeout == 0.0
        with pytest.raises(ValueError, match="kill_timeout"):
            Config.from_config({"kill_timeout": "soon"})

    def test_the_method_is_read_from_the_section(self) -> None:
        """Every key the section accepts reaches the config: none is checked
        and then left at its default."""
        config = Config.from_config({"process": {"method": "spawn"}})
        assert config.process.method == "spawn"

    def test_a_config_section_is_read_as_a_mapping(self) -> None:
        section = DotDict({"process": {"method": "spawn"}, "stop_timeout": "1m"})
        config = Config.from_config(section)
        assert (config.process.method, config.stop_timeout) == ("spawn", 60.0)

    @pytest.mark.parametrize(
        "section",
        [{"stop_timout": 1}, {"process": {"methd": "spawn"}}],
        ids=["top", "process"],
    )
    def test_an_unknown_key_is_refused(self, section: dict) -> None:
        with pytest.raises(ValueError, match="timout|methd"):
            Config.from_config(section)

    @pytest.mark.parametrize("target", list(Target))
    def test_the_default_target_is_read_by_its_value(self, target: Target) -> None:
        config = Config.from_config({"default_target": target.value})
        assert config.default_target is target

    @pytest.mark.parametrize("bad", ["remote", "LOCAL", None, 1])
    def test_an_unknown_default_target_is_refused_with_the_known_ones(
        self, bad: object
    ) -> None:
        with pytest.raises(ValueError, match="'local', 'sched', 'isolated'"):
            Config.from_config({"default_target": bad})

    @pytest.mark.parametrize("bad", ["soon", True, None])
    def test_a_bad_duration_is_refused(self, bad: object) -> None:
        with pytest.raises(ValueError, match="stop_timeout"):
            Config.from_config({"stop_timeout": bad})


class TestFactory:
    # An app config's runtime section, as Factory takes it
    RUNTIMES = DotDict(
        {
            "runtime": {
                "default": {"process": {"method": "forkserver"}},
                "compute": {"process": {"method": "spawn"}, "stop_timeout": "30s"},
            }
        }
    ).runtime

    def test_a_runtime_by_name_from_its_section(self) -> None:
        lg = LoggerFactory.create("/app", LogConfig.from_params(level="warning"))
        rt = Factory(lg, self.RUNTIMES).create("compute")
        assert isinstance(rt, Runtime)
        assert rt.config.process.method == "spawn"
        assert rt.config.stop_timeout == 30.0

    def test_a_plain_dict_is_a_section(self) -> None:
        factory = Factory(MagicMock(), {"compute": {"stop_timeout": "30s"}})
        assert factory.config("compute").stop_timeout == 30.0

    def test_the_name_defaults_to_default(self) -> None:
        factory = Factory(MagicMock(), self.RUNTIMES)
        assert factory.config() == Config()

    def test_an_unknown_name_is_refused_with_the_known_ones(self) -> None:
        with pytest.raises(KeyError, match="'compute', 'default'"):
            Factory(MagicMock(), self.RUNTIMES).config("comptue")

    def test_without_a_section_the_default_runtime_has_the_defaults(self) -> None:
        lg = LoggerFactory.create("/app", LogConfig.from_params(level="warning"))
        rt = Factory(lg).create()
        assert rt.config == Config()
        assert rt.lg.name == "/app/runtime"

    def test_a_section_without_the_default_still_gives_it(self) -> None:
        factory = Factory(MagicMock(), {"compute": {}})
        assert factory.config() == Config()

    def test_a_named_runtime_must_be_declared(self) -> None:
        with pytest.raises(KeyError, match="no runtime 'compute'"):
            Factory(MagicMock()).config("compute")

    @pytest.mark.parametrize(
        ("name", "topic"),
        [("default", "/app/runtime"), ("compute", "/app/runtime/compute")],
    )
    def test_a_runtime_logs_under_its_own_topic(self, name: str, topic: str) -> None:
        lg = LoggerFactory.create("/app", LogConfig.from_params(level="warning"))
        rt = Factory(lg, self.RUNTIMES).create(name)
        assert rt.lg.name == topic
