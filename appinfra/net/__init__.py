# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Networking tools: TCP/HTTP servers and address checks."""

from .address import is_local_ip, reaches_listener, resolve_ips
from .errors import (
    HandlerError,
    ServerError,
    ServerShutdownError,
    ServerStartupError,
)
from .http import RequestHandler as HTTPRequestHandler
from .tcp import Server as TCPServer

__all__ = [
    # Server
    "TCPServer",
    "HTTPRequestHandler",
    # Addresses
    "resolve_ips",
    "is_local_ip",
    "reaches_listener",
    # Exceptions
    "ServerError",
    "ServerStartupError",
    "ServerShutdownError",
    "HandlerError",
]
