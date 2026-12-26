# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Tests for app/builder/configurer/runtime.py: the App's runtime and services."""

import pytest

from appinfra.app.builder.app import AppBuilder
from appinfra.service import Service


class MyService(Service):
    """A service with nothing to do."""

    name = "mine"

    def run(self) -> None:
        """Wait for the stop."""
        self.stopping.wait()


def make(lg: object, config: object) -> Service:
    """A service made with the App's logger and config."""
    return MyService()


def test_the_block_declares_the_runtime_and_its_services():
    """The built App has the name, and the services in their order."""
    service = MyService()
    block = AppBuilder("test").runtime("compute")
    assert block.with_service(service).with_service(make) is block

    spec = block.done().build()._runtime_spec
    assert (spec.name, spec.services) == ("compute", [service, make])


def test_an_app_without_the_block_has_no_runtime():
    """Its runtime and services say so."""
    app = AppBuilder("test").build()
    assert app._runtime_spec is None
    with pytest.raises(RuntimeError, match=r"AppBuilder\.runtime\(\)"):
        _ = app.runtime
    with pytest.raises(RuntimeError, match=r"AppBuilder\.runtime\(\)"):
        _ = app.services


def test_the_block_is_open_until_done():
    """As any other: build() names it."""
    builder = AppBuilder("test")
    block = builder.runtime()
    with pytest.raises(ValueError, match="runtime block opened at"):
        builder.build()
    assert block.done().build()._runtime_spec.name == "default"


def test_an_app_has_one_runtime():
    """A second runtime() is refused, the first kept."""
    builder = AppBuilder("test").runtime("compute").done()
    with pytest.raises(ValueError, match="one runtime"):
        builder.runtime()
    assert builder.build()._runtime_spec.name == "compute"


def test_what_is_no_service_is_refused():
    """Neither a Service nor a function."""
    with pytest.raises(TypeError, match="not 'mine'"):
        AppBuilder("test").runtime().with_service("mine")
