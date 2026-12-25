# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""An App that runs the runtime and services AppBuilder.runtime() declares."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from typing import Any

import pytest

from appinfra.app import App, AppBuilder
from appinfra.app.tools.base import Tool, ToolConfig
from appinfra.runtime import NotRunningError, Runtime, Target
from appinfra.service import Service

DUE = 30.0


class Greeter(Service):
    """A service here that greets as its config says, until stopped."""

    default_target = Target.LOCAL

    def __init__(self, name: str, greeting: str = "hello") -> None:
        self._name, self.greeting = name, greeting

    @property
    def name(self) -> str:
        """The name given."""
        return self._name

    def run(self) -> None:
        """Wait for the stop."""
        self.stopping.wait()


class Calls(Tool):
    """A tool that calls *body* with its App."""

    def __init__(self, body: Callable[[App], Any]) -> None:
        super().__init__(None, ToolConfig(name="calls"))
        self._body = body

    def run(self, **kwargs: Any) -> int:
        """Call the body."""
        self._body(self.app)
        return 0


@pytest.fixture
def builder(monkeypatch: pytest.MonkeyPatch) -> AppBuilder:
    """A builder of an App run with no arguments."""
    monkeypatch.setattr(sys, "argv", ["app"])
    return AppBuilder("app")


def test_the_services_run_while_the_tool_does(builder: AppBuilder) -> None:
    """One given, one made from the config; ended before the shutdown hooks."""
    seen: list[Any] = []
    made: list[Greeter] = []
    runtimes: list[Runtime] = []

    def make(config: Any) -> Service:
        made.append(Greeter("made", config.greeting))
        return made[0]

    def body(app: App) -> None:
        runtimes.append(app.runtime)
        services = app.services
        seen.extend(services.wait_ready(n, DUE).alive() for n in ("given", "made"))
        seen.append(app.runtime.spawn(len, "four", target=Target.LOCAL).wait(DUE))

    def hook(context: Any) -> None:
        with pytest.raises(NotRunningError):
            runtimes[0].spawn(len, "", target=Target.LOCAL)
        seen.append("hook")

    app = (
        builder.config.with_value("greeting", "hi")
        .done()
        .runtime()
        .with_service(Greeter("given"))
        .with_service(make)
        .done()
        .tools.with_tool(Calls(body))
        .with_main("calls")
        .done()
        .lifecycle.with_hook("shutdown", hook)
        .done()
        .build()
    )
    assert app.main() == 0
    assert seen == [True, True, 4, "hook"]
    assert made[0].greeting == "hi"
    with pytest.raises(RuntimeError, match="runs no runtime"):
        _ = app.runtime


def test_the_runtime_is_the_configs_entry(builder: AppBuilder) -> None:
    """Of the name given, in its runtime section."""
    seen: list[float] = []
    app = (
        builder.config.with_value("runtime.compute.stop_timeout", "7s")
        .done()
        .runtime(name="compute")
        .done()
        .tools.with_tool(
            Calls(lambda app: seen.append(app.runtime.config.stop_timeout))
        )
        .with_main("calls")
        .done()
        .build()
    )
    assert app.main() == 0
    assert seen == [7.0]


def test_an_app_without_a_runtime_does_not_import_it() -> None:
    """The runtime costs only the App that has one."""
    code = (
        "import sys; from appinfra.app import AppBuilder; "
        "AppBuilder('app').build(); "
        "sys.exit('appinfra.runtime' in sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", code], timeout=DUE).returncode == 0
