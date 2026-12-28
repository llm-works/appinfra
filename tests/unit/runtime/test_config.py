# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""runtime.Config: what a runtime is configured with, from code or from a config
section."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from appinfra.dot_dict import DotDict
from appinfra.runtime import Config, ProcessConfig, ReducedTimeout, Runtime, Target
from appinfra.runtime.chan.wire import WIRES
from tests.helpers.runtime import local_config


class TestConfig:
    def test_the_defaults(self) -> None:
        config = Config()
        assert config.process.method == "forkserver"
        assert config.stop_timeout == 5.0
        assert config.stop_share == ReducedTimeout.share == 0.7
        assert config.kill_timeout == 1.0
        assert config.default_target is Target.LOCAL

    @pytest.mark.parametrize("bad", [0, 1.5, -0.1, float("nan"), True, "0.5"])
    def test_a_stop_share_is_in_zero_to_one(self, bad: object) -> None:
        with pytest.raises(ValueError, match="stop_share must be in"):
            Config(stop_share=bad)  # type: ignore[arg-type]

    def test_a_section_gives_the_stop_share(self) -> None:
        assert Config.from_config({"stop_share": 0.5}).stop_share == 0.5
        assert Config.from_config({"stop_share": 1}).stop_share == 1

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
            Runtime(MagicMock(), local_config()).spawn(abs, 1, target=Target.SCHED)

    def test_no_kill_timeout_is_allowed(self) -> None:
        """A task its hard stop did not end at once is lost then."""
        assert Config(kill_timeout=0).kill_timeout == 0

    @pytest.mark.parametrize("bad", [-1.0, float("inf"), True, Decimal("1e1000")])
    def test_a_kill_timeout_must_be_finite_and_not_negative(self, bad: float) -> None:
        with pytest.raises(ValueError, match="kill_timeout"):
            Config(kill_timeout=bad)

    def test_fork_is_refused_for_the_runtimes_threads(self) -> None:
        with pytest.raises(ValueError, match="threads"):
            ProcessConfig(method="fork")

    def test_an_unknown_method_is_refused(self) -> None:
        with pytest.raises(ValueError, match="'thread'"):
            ProcessConfig(method="thread")

    @pytest.mark.parametrize("bad", [0, -1, 1 << 31, 1.5, True, "64k"])
    def test_a_log_buffer_must_be_an_int_a_socket_takes(self, bad: object) -> None:
        with pytest.raises(ValueError, match="log_buffer"):
            ProcessConfig(log_buffer=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", [0, 1, "no", None])
    def test_own_process_group_must_be_a_bool(self, bad: object) -> None:
        with pytest.raises(ValueError, match="own_process_group"):
            ProcessConfig(own_process_group=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", ["smoke", "", None, ["pickle"]])
    def test_an_unknown_wire_is_refused_with_the_known_ones(self, bad: object) -> None:
        with pytest.raises(ValueError, match="wire must be one of .*'pickle'"):
            ProcessConfig(wire=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad",
        [
            0,
            -1.0,
            float("inf"),
            pytest.param(10**400, id="too-large"),
            Decimal("1e1000"),
            Decimal("1e-1000"),
        ],
    )
    def test_seconds_must_be_positive_and_finite(self, bad: float) -> None:
        """Also as the float they are kept as."""
        with pytest.raises(ValueError, match="stop_timeout"):
            Config(stop_timeout=bad)

    def test_seconds_are_kept_as_floats(self) -> None:
        config = Config(stop_timeout=Decimal(2), kill_timeout=Decimal(1))  # type: ignore[arg-type]
        seconds = (config.stop_timeout, config.kill_timeout)
        assert seconds == (2.0, 1.0)
        assert [type(number) for number in seconds] == [float, float]


class TestFromConfig:
    def test_an_empty_section_is_the_defaults(self) -> None:
        assert Config.from_config({}) == Config()

    def test_durations_as_strings_or_seconds(self) -> None:
        config = Config.from_config(
            {"process": {"method": "spawn"}, "stop_timeout": "500ms"}
        )
        assert config == Config(process=ProcessConfig(method="spawn"), stop_timeout=0.5)
        assert Config.from_config({"stop_timeout": 12}).stop_timeout == 12.0

    @pytest.mark.parametrize("value", ["soon", None, True, [1]])
    def test_neither_seconds_nor_a_duration_is_refused(self, value: object) -> None:
        with pytest.raises(
            ValueError, match="stop_timeout must be seconds or a duration"
        ):
            Config.from_config({"stop_timeout": value})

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

    def test_the_log_buffer_is_read_from_the_section(self) -> None:
        config = Config.from_config({"process": {"log_buffer": 65536}})
        assert config.process.log_buffer == 65536

    def test_own_process_group_is_read_from_the_section(self) -> None:
        assert ProcessConfig().own_process_group  # out of the terminal's Ctrl-C
        config = Config.from_config({"process": {"own_process_group": False}})
        assert config.process.own_process_group is False

    def test_the_wire_is_read_from_the_section(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(WIRES, "other", WIRES["pickle"])
        config = Config.from_config({"process": {"wire": "other"}})
        assert config.process.wire == "other"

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
