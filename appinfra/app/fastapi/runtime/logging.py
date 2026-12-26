# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""uvicorn's logging in the program's process, and the subprocess's own."""

import logging
import sys
from pathlib import Path
from typing import TextIO


def add_uvicorn_handlers() -> None:
    """Turn uvicorn's loggers on and give them its default console handlers,
    unless they have some; for a uvicorn.Config with log_config=None."""
    # Not by its default log_config: dictConfig() closes the program's handlers
    from uvicorn.config import LOGGING_CONFIG
    from uvicorn.logging import AccessFormatter, DefaultFormatter

    for name in LOGGING_CONFIG["loggers"]:
        logging.getLogger(name).disabled = False  # as its log_config does
    formats = LOGGING_CONFIG["formatters"]
    for name, formatter, stream in (
        ("uvicorn", DefaultFormatter(formats["default"]["fmt"]), sys.stderr),
        ("uvicorn.access", AccessFormatter(formats["access"]["fmt"]), sys.stdout),
    ):
        logger = logging.getLogger(name)
        if not logger.handlers:
            handler = logging.StreamHandler(stream)
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            logger.propagate = False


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
