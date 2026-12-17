# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Subprocess logging isolation utilities."""

import logging
import sys
from pathlib import Path
from typing import TextIO


def setup_subprocess_logging(
    log_file: str | None,
    log_level: str = "INFO",
    redirect_stdio: bool = True,
) -> logging.Logger:
    """Send the subprocess's logging, and its stdout and stderr, to *log_file*,
    appended to; call it before the app is built. None: leave them be."""
    logger = logging.getLogger("fastapi.subprocess")

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)

        # Configure file handler
        handler = logging.FileHandler(log_file)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )

        # MUST replace root logger handlers (not just add)
        # This ensures subprocess logs don't go to parent process handlers
        logging.root.handlers = [handler]
        logging.root.setLevel(getattr(logging, log_level.upper(), logging.INFO))

        # Redirect stdout/stderr for libraries that print directly
        # (e.g., native code, C extensions that bypass Python logging)
        if redirect_stdio:
            log_stream = open(log_file, "a")  # noqa: SIM115
            sys.stdout = log_stream
            sys.stderr = log_stream

    return logger


def restore_stdio(
    original_stdout: TextIO | None = None,
    original_stderr: TextIO | None = None,
) -> None:
    """Restore stdout and stderr, by default the interpreter's own."""
    sys.stdout = original_stdout or sys.__stdout__
    sys.stderr = original_stderr or sys.__stderr__
