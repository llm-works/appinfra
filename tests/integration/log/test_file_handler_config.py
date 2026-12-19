# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""A rotating file handler from config names its file with ``file:``, as a plain one does."""

from __future__ import annotations

import logging.handlers
from pathlib import Path

import pytest

from appinfra.config import Config
from appinfra.log import LogConfig
from appinfra.log.handler_factory import HandlerRegistry

_ETC = Path(__file__).parents[3] / "etc"


@pytest.mark.usefixtures("clean_env")
def test_the_shipped_file_handler_builds_once_enabled(tmp_path: Path) -> None:
    section = Config.from_path(_ETC / "lg.yaml").logging.handlers.file.dict()
    section.update(enabled=True, file=str(tmp_path / "app.log"))
    registry = HandlerRegistry()
    registry.add_handler_from_config(section)
    handler = registry.handlers[0].create_handler(LogConfig.from_params(level="info"))
    try:
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert handler.maxBytes == 50 * 1024 * 1024
        assert handler.baseFilename == str(tmp_path / "app.log")
    finally:
        handler.close()


@pytest.mark.parametrize("kind", ["rotating_file", "timed_rotating_file"])
def test_a_rotating_handler_takes_file(kind: str, tmp_path: Path) -> None:
    registry = HandlerRegistry()
    registry.add_handler_from_config({"type": kind, "file": str(tmp_path / "x.log")})
    assert str(registry.handlers[0].filename) == str(tmp_path / "x.log")
