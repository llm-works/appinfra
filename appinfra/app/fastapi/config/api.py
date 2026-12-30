# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""HTTP API server configuration."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .ipc import IPCConfig
from .uvicorn import UvicornConfig

# FastAPI's OTel log records call opentelemetry._logs.get_logger() on every request,
# which opentelemetry-api 1.46 no longer takes as FastAPI 0.142 to 0.165.1 call it: every
# request raises. Fixed in FastAPI 0.165.2: drop this default once the fastapi floor is there
TELEMETRY_DEFAULT: dict[str, Any] = {"logs": False}


@dataclass
class ApiConfig:
    """An HTTP API server's configuration.

    port 0 lets the OS pick one, as Server.port gives. A docs_url, redoc_url
    or openapi_url of None does not serve that page. max_restarts counts
    restarts in a row, 0 for no limit; a run that serves starts it again.
    start_timeout is the seconds a run has to serve. ipc holds IPC's settings,
    for a server built with_ipc(). telemetry is FastAPI's OpenTelemetry
    options, over TELEMETRY_DEFAULT.
    """

    host: str = "0.0.0.0"
    port: int = 8000
    title: str = "API Server"
    description: str = ""
    version: str = "0.1.0"
    # Off by default: the schema lists every route, so serving it is opt-in.
    docs_url: str | None = None
    redoc_url: str | None = None
    openapi_url: str | None = None
    response_timeout: float = 60.0
    log_file: str | None = None
    auto_restart: bool = True
    restart_delay: float = 1.0
    max_restarts: int = 5
    start_timeout: float = 30.0
    uvicorn: UvicornConfig = field(default_factory=UvicornConfig)
    ipc: IPCConfig | None = None
    telemetry: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Layer the given telemetry options over appinfra's default."""
        if not isinstance(self.telemetry, Mapping):
            raise TypeError(
                "ApiConfig.telemetry must be a mapping (api.telemetry in the config), "
                f"got {type(self.telemetry).__name__}"
            )
        self.telemetry = {**TELEMETRY_DEFAULT, **self.telemetry}
