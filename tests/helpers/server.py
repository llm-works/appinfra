# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The processes of a FastAPI server."""

from typing import Any


def pids_of(server: Any) -> set[int | None]:
    """The pids of the processes *server* runs now."""
    return {process.detail().pid for process in server.processes}
