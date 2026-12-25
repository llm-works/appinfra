# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The shipped etc/fastapi.yaml loads into the config classes, as its usage
comment shows."""

from __future__ import annotations

from pathlib import Path

from appinfra.app.fastapi import ApiConfig, IPCConfig, UvicornConfig
from appinfra.yaml import load_file

CONFIG = Path(__file__).resolve().parents[2] / "appinfra/etc/fastapi.yaml"


def test_each_section_loads_into_its_config() -> None:
    config = load_file(CONFIG)
    ipc = IPCConfig(**config["ipc"])
    api = ApiConfig(**config["api"], ipc=ipc)
    uvicorn = UvicornConfig(**config["uvicorn"])
    assert (api.port, api.ipc) == (8000, ipc)
    assert uvicorn == UvicornConfig()  # the file shows the defaults
    assert api.telemetry == {"logs": False}
    assert (api.response_timeout, ipc.response_timeout) == (60.0, 60.0)
