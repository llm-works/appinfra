# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The address helpers, on real sockets."""

from __future__ import annotations

import pytest

from appinfra.net import is_local_ip, reaches_listener, resolve_ips


@pytest.mark.parametrize(("ip", "local"), [("127.0.0.1", True), ("192.0.2.1", False)])
def test_only_this_machines_addresses_are_local(ip: str, local: bool) -> None:
    # 192.0.2.0/24 is TEST-NET-1: documentation only, never assigned to a host
    assert is_local_ip(ip) is local


def test_an_ip_resolves_to_itself() -> None:
    assert resolve_ips("127.0.0.1") == {"127.0.0.1"}


def test_localhost_resolves_to_loopback() -> None:
    assert "127.0.0.1" in resolve_ips("localhost")


def test_an_unknown_name_resolves_to_nothing() -> None:
    assert resolve_ips("no-such-host.invalid") == set()  # .invalid never resolves


@pytest.mark.parametrize(
    ("host", "bind_host", "reached"),
    [
        ("localhost", "127.0.0.1", True),
        ("0.0.0.0", "127.0.0.1", True),
        ("localhost", "0.0.0.0", True),
        ("192.0.2.1", "0.0.0.0", False),
        ("no-such-host.invalid", "0.0.0.0", False),
    ],
)
def test_reaches_with_real_resolution(host: str, bind_host: str, reached: bool) -> None:
    assert reaches_listener(host, 8000, bind_host, 8000) is reached
