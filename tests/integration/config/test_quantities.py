# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""INFRA_* overrides of !duration and !size values are read as their kind."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from appinfra.config import Config
from appinfra.errors import ConfigError
from appinfra.runtime import Factory, InboxConfig

_CONFIG = """\
svc:
  timeout: !duration 5s
  buffer: !size 256KB
  name: web
"""

_ETC = Path(__file__).parents[3] / "etc"


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(_CONFIG)
    return path


@pytest.mark.usefixtures("clean_env")
class TestOverrides:
    @pytest.mark.parametrize(
        ("env", "key", "value"),
        [
            ("INFRA_SVC_TIMEOUT", "timeout", ("10s", 10.0)),
            ("INFRA_SVC_TIMEOUT", "timeout", ("7", 7.0)),
            ("INFRA_SVC_BUFFER", "buffer", ("1MB", 1048576)),
            ("INFRA_SVC_BUFFER", "buffer", ("4096", 4096)),
        ],
    )
    def test_an_override_is_read_as_the_kind(
        self, config_file: Path, monkeypatch, env: str, key: str, value: tuple
    ) -> None:
        raw, expected = value
        monkeypatch.setenv(env, raw)
        loaded = Config.from_path(config_file).svc[key]
        assert loaded == expected
        assert type(loaded) is type(expected)

    def test_a_null_override_clears_the_value(
        self, config_file: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("INFRA_SVC_TIMEOUT", "null")
        assert Config.from_path(config_file).svc.timeout is None

    def test_a_bad_override_names_its_variable(
        self, config_file: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("INFRA_SVC_TIMEOUT", "soon")
        with pytest.raises(ConfigError, match="INFRA_SVC_TIMEOUT.*'soon'"):
            Config.from_path(config_file)

    def test_get_env_overrides_reports_the_value_applied(
        self, config_file: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("INFRA_SVC_TIMEOUT", "1m")
        monkeypatch.setenv("INFRA_SVC_NAME", "api")
        overrides = Config.from_path(config_file).get_env_overrides()
        assert overrides == {"svc.timeout": 60.0, "svc.name": "api"}

    def test_get_env_overrides_reports_what_the_config_holds(
        self, config_file: Path, monkeypatch
    ) -> None:
        """An override changed after the load, with no reload, is not applied."""
        monkeypatch.setenv("INFRA_SVC_TIMEOUT", "1m")
        config = Config.from_path(config_file)
        monkeypatch.setenv("INFRA_SVC_TIMEOUT", "2m")
        assert config.svc.timeout == config.get_env_overrides()["svc.timeout"] == 60.0

    def test_get_env_overrides_reports_a_list_as_stored(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A scalar override of a list is stored as a list, and reported as one."""
        path = tmp_path / "config.yaml"
        path.write_text("items: [a, b]\n")
        monkeypatch.setenv("INFRA_ITEMS", "x")
        config = Config.from_path(path)
        assert config["items"] == config.get_env_overrides()["items"] == ["x"]

    @pytest.mark.parametrize(("override", "expected"), [("1MB", 1048576), (None, None)])
    def test_an_unset_optional_variable_keeps_its_kind(
        self, tmp_path: Path, monkeypatch, override: str | None, expected: int | None
    ) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("buffer: !env? TEST_UNSET_CACHE_SIZE !size\n")
        monkeypatch.delenv("TEST_UNSET_CACHE_SIZE", raising=False)
        if override is not None:
            monkeypatch.setenv("INFRA_BUFFER", override)
        assert Config.from_path(path).buffer == expected

    def test_a_value_from_an_include_keeps_its_kind(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        (tmp_path / "svc.yaml").write_text("timeout: !duration 5s\n")
        (tmp_path / "base.yaml").write_text("pool: {wait: !duration 1s}\n")
        main = tmp_path / "config.yaml"
        main.write_text(
            '!include "./base.yaml"\n'
            'svc: !include "./svc.yaml"\n'
            "merged:\n"
            '  <<: !include "./svc.yaml"\n'
        )
        monkeypatch.setenv("INFRA_SVC_TIMEOUT", "2s")
        monkeypatch.setenv("INFRA_POOL_WAIT", "250ms")
        monkeypatch.setenv("INFRA_MERGED_TIMEOUT", "3s")
        config = Config.from_path(main)
        assert (config.svc.timeout, config.pool.wait) == (2.0, 0.25)
        assert config.merged.timeout == 3.0

    def test_a_deep_merged_include_keeps_the_kind(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        (tmp_path / "child.yaml").write_text(
            "timeout: !duration 5s\nnested: {buf: !size 1KB}\n"
        )
        main = tmp_path / "config.yaml"
        main.write_text('svc:\n  <<: !deep !include "./child.yaml"\n  extra: 1\n')
        monkeypatch.setenv("INFRA_SVC_TIMEOUT", "9s")
        svc = Config.from_path(main).svc
        assert (svc.timeout, svc.nested.buf, svc.extra) == (9.0, 1024, 1)
        assert (type(svc.timeout), type(svc.nested.buf)) == (float, int)


@pytest.mark.usefixtures("clean_env")
def test_the_runtime_reads_etc_runtime_yaml(monkeypatch) -> None:
    monkeypatch.setenv("INFRA_RUNTIME_DEFAULT_STOP_TIMEOUT", "10s")
    config = Config.from_path(_ETC / "runtime.yaml")
    runtime = Factory(MagicMock(), config.runtime).runtime_config("default")
    assert (runtime.stop_timeout, runtime.kill_timeout) == (10.0, 1.0)
    assert runtime.process.log_buffer == 256 * 1024


@pytest.mark.usefixtures("clean_env")
def test_an_inbox_reads_etc_runtime_yaml(monkeypatch) -> None:
    """Its values there are InboxConfig's defaults, and can be overridden."""

    def read() -> InboxConfig:
        config = Config.from_path(_ETC / "runtime.yaml")
        return Factory(MagicMock(), config.runtime).inbox_config()

    assert read() == InboxConfig()
    monkeypatch.setenv("INFRA_RUNTIME_DEFAULT_INBOX_MAX_UNREAD", "4MB")
    assert read() == InboxConfig(max_unread=4 << 20)
