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
    """
    HTTP API server configuration.

    Combines server binding, OpenAPI metadata, subprocess settings, and
    nested uvicorn/IPC configuration.

    Attributes:
        host: Bind address (default: "0.0.0.0")
        port: Bind port (default: 8000); in subprocess mode, 0 lets the OS pick one,
            which Server.port gives once start_subprocess() returns
        title: API title for OpenAPI docs (default: "API Server")
        description: API description for OpenAPI docs
        version: API version (default: "0.1.0")
        docs_url: Path of the Swagger UI page, or None to not serve it
            (default: None). Also controls /docs/oauth2-redirect.
        redoc_url: Path of the ReDoc page, or None to not serve it
            (default: None)
        openapi_url: Path of the OpenAPI schema, or None to not serve it
            (default: None). The docs pages need it to render.
        response_timeout: Default response timeout in seconds (default: 60.0).
            Used when IPC is not configured.
        log_file: Path for subprocess log isolation (optional).
            When set, subprocess logs are written to this file and
            stdout/stderr are redirected.
        auto_restart: Restart subprocess on crash (default: True)
        restart_delay: Delay before restart in seconds (default: 1.0)
        max_restarts: Restarts in a row before giving up; a run that serves
            starts the count again (default: 5, 0=unlimited)
        start_timeout: Seconds each run has to serve, else it is stopped and
            counts as a failure (default: 30.0)
        uvicorn: Uvicorn server configuration
        ipc: IPC configuration (None = direct mode, no subprocess)
        telemetry: FastAPI's native OpenTelemetry options (`tracing`, `metrics`,
            `logs`, `operation_spans`), over appinfra's default (`logs` off: on
            opentelemetry-api 1.46 FastAPI's log records fail every request),
            then FastAPI's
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
