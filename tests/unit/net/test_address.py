# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""reaches_listener(): which addresses reach a listener, on a fake network."""

from __future__ import annotations

import pytest

from appinfra.net import address, reaches_listener

# This machine has loopback and 10.0.0.5 (named gpu-box); 10.0.0.9 is another one
_DNS = {
    "localhost": {"127.0.0.1", "::1"},
    "127.0.0.1": {"127.0.0.1"},
    "127.0.1.1": {"127.0.1.1"},
    "::1": {"::1"},
    "0.0.0.0": {"0.0.0.0"},
    "::": {"::"},
    "10.0.0.5": {"10.0.0.5"},
    "gpu-box": {"10.0.0.5"},
    "10.0.0.9": {"10.0.0.9"},
}
_LOCAL = {"127.0.0.1", "127.0.1.1", "::1", "0.0.0.0", "::", "10.0.0.5"}


@pytest.fixture(autouse=True)
def _network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(address, "resolve_ips", lambda host: _DNS.get(host, set()))
    monkeypatch.setattr(address, "is_local_ip", lambda ip: ip in _LOCAL)


@pytest.mark.parametrize("bind_host", ["0.0.0.0", "::", ""])
@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "127.0.0.1",
        "127.0.1.1",
        "::1",
        "0.0.0.0",
        "::",
        "10.0.0.5",
        "gpu-box",
    ],
)
def test_a_wildcard_bind_answers_on_every_local_address(
    host: str, bind_host: str
) -> None:
    assert reaches_listener(host, 8000, bind_host, 8000)


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("localhost", 8100),  # another port
        ("10.0.0.9", 8000),  # another machine, same port number
        ("no-such-host", 8000),  # does not resolve
    ],
)
def test_other_addresses_do_not_reach_a_wildcard_bind(host: str, port: int) -> None:
    assert not reaches_listener(host, port, "0.0.0.0", 8000)


@pytest.mark.parametrize(
    ("host", "bind_host", "reached"),
    [
        ("localhost", "127.0.0.1", True),
        ("127.0.0.1", "localhost", True),
        ("0.0.0.0", "127.0.0.1", True),  # connecting to 0.0.0.0 reaches loopback
        ("::", "::1", True),
        ("127.0.1.1", "127.0.0.1", False),  # another loopback address
        ("10.0.0.5", "127.0.0.1", False),
        ("gpu-box", "10.0.0.5", True),
        ("localhost", "10.0.0.5", False),  # loopback, listener on the LAN
        ("localhost", "no-such-host", False),
    ],
)
def test_a_specific_bind_answers_on_its_own_addresses(
    host: str, bind_host: str, reached: bool
) -> None:
    assert reaches_listener(host, 8000, bind_host, 8000) is reached
