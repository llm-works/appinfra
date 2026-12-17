# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""FastAPI framework exceptions."""


class CallbackError(RuntimeError):
    """A callback given to ServerBuilder failed; the error is its cause."""


class StartError(RuntimeError):
    """A server's subprocess did not come up: it ended, was stopped, or did
    not serve in time."""


class StartTimeoutError(StartError, TimeoutError):
    """A server's subprocess did not serve in time."""


class ConfigError(Exception):
    """Error raised for invalid server configuration.

    This exception is raised at build time when the server configuration
    is invalid or contains conflicting settings.
    """
