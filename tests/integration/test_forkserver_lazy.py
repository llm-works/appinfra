# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""What a subprocess-mode server sends its subprocess: the builder's steps,
pickled at the spawn. A nested closure does not pickle, so the start fails at
once; wrapped in Lazy, it is made in the subprocess instead."""

from __future__ import annotations

from typing import Any

import pytest
import requests

from appinfra.runtime import Lazy


def _fastapi_available() -> bool:
    try:
        from appinfra.app.fastapi.runtime.app import FASTAPI_AVAILABLE

        return FASTAPI_AVAILABLE
    except ImportError:
        return False


if not _fastapi_available():
    pytest.skip("FastAPI not available (may be shadowed)", allow_module_level=True)


def _nested() -> Any:
    """A closure: its __qualname__ has <locals>, which pickle cannot find."""

    async def health() -> dict[str, bool]:
        return {"ready": True}

    return health


# Set by the startup callback, in the subprocess's copy of this module
_started: list[bool] = []


def _build_health(_cfg: Any = None) -> Any:
    """A module-level factory for Lazy: the closure is made in the subprocess."""

    async def health() -> dict[str, bool]:
        return {"started": bool(_started)}

    return health


def _build_startup(_cfg: Any = None) -> Any:
    async def on_startup(app: Any) -> None:
        _started.append(True)

    return on_startup


async def _ok() -> dict[str, bool]:
    return {"ok": True}


def _server(
    handler: Any, startup: Any = None, on_error: Any = None, restarts: bool = False
) -> Any:
    """*on_error* handles ValueError; *restarts* keeps the default restarts,
    with no delay, else none."""
    from appinfra.app.fastapi import ServerBuilder
    from appinfra.log import Logger

    builder = ServerBuilder(Logger("test-lazy"), "test-lazy").with_host("127.0.0.1")
    builder.with_port(0).routes.with_route("/health", handler)
    if on_error is not None:
        builder.routes.with_exception_handler(ValueError, on_error)
    if startup is not None:
        builder.with_on_startup(startup)
    facet = builder.subprocess.with_ipc()
    if restarts:
        facet.with_restart_delay(0.0)
    else:
        facet.with_auto_restart(False)
    return facet.done().build()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"handler": _nested()},
        {"handler": _ok, "on_error": _nested(), "restarts": True},
    ],
    ids=["route", "exception-handler-restarted"],
)
def test_a_nested_closure_fails_the_start_at_once(kwargs: dict[str, Any]) -> None:
    """With StartError, a restart due included."""
    from appinfra.app.fastapi.errors import StartError

    server = _server(**kwargs)

    with pytest.raises(StartError, match="local"):
        server.start_subprocess()

    assert not server.is_running


def test_lazy_handlers_are_made_in_the_subprocess() -> None:
    """A route handler and a startup callback, both from Lazy."""
    server = _server(
        Lazy(f"{__name__}:_build_health"), Lazy(f"{__name__}:_build_startup")
    )
    server.start_subprocess()
    try:
        url = f"http://127.0.0.1:{server.port}/health"
        assert requests.get(url, timeout=10.0).json() == {"started": True}
    finally:
        server.stop(timeout=5.0)
