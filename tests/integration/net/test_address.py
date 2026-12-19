# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""The address helpers, on real sockets."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from appinfra.net import is_local_ip, reaches_listener, resolve_ips


def _nonlocal_bind(path: Path = Path("/proc/sys/net/ipv4/ip_nonlocal_bind")) -> bool:
    """Return whether this host lets a socket bind IPv4 addresses it does not own."""
    try:
        return path.read_text().strip() == "1"
    except OSError:  # not Linux
        return False


# 192.0.2.0/24 is TEST-NET-1: documentation only, never assigned to a host. Where
# any address can be bound, is_local_ip() cannot tell it is not this machine's.
_NOT_LOCAL = pytest.mark.skipif(
    _nonlocal_bind(), reason="net.ipv4.ip_nonlocal_bind is set"
)


@pytest.mark.parametrize(
    ("ip", "local"),
    [("127.0.0.1", True), pytest.param("192.0.2.1", False, marks=_NOT_LOCAL)],
)
def test_only_this_machines_addresses_are_local(ip: str, local: bool) -> None:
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
        ("::1", "0.0.0.0", False),  # an IPv4 listener does not answer on IPv6
        ("127.0.0.1", "::", False),  # nor an IPv6 one on IPv4
        ("::ffff:127.0.0.1", "0.0.0.0", True),  # an IPv4-mapped address is IPv4
        ("::ffff:127.0.0.1", "127.0.0.1", True),
        pytest.param("192.0.2.1", "0.0.0.0", False, marks=_NOT_LOCAL),
        ("no-such-host.invalid", "0.0.0.0", False),
    ],
)
def test_reaches_with_real_resolution(host: str, bind_host: str, reached: bool) -> None:
    assert reaches_listener(host, 8000, bind_host=bind_host, bind_port=8000) is reached


def _link_local() -> str | None:
    """Return one of this host's link-local IPv6 addresses as ip%index, or None."""
    try:
        lines = Path("/proc/net/if_inet6").read_text().splitlines()
    except OSError:  # not Linux
        return None
    for line in lines:
        hexip, index, _, scope, flags, *_ = line.split()
        # link scope, and not tentative (0x40) or failed (0x08) address detection
        if scope == "20" and not int(flags, 16) & 0x48:
            ip = ":".join(hexip[i : i + 4] for i in range(0, 32, 4))
            return f"{ip}%{int(index, 16)}"
    return None


_LINK_LOCAL = _link_local()


@pytest.mark.skipif(_LINK_LOCAL is None, reason="no link-local IPv6 address")
def test_a_scoped_link_local_address_of_this_host_is_local() -> None:
    assert _LINK_LOCAL is not None
    assert is_local_ip(_LINK_LOCAL)
    assert reaches_listener(_LINK_LOCAL, 8000, bind_host="::", bind_port=8000)


@pytest.mark.skipif(not socket.has_dualstack_ipv6(), reason="no dual-stack IPv6")
def test_a_dual_stack_listener_is_reached_over_ipv4() -> None:
    """What a real IPv4 connect reaches, reaches_listener() says it reaches."""
    with socket.create_server(
        ("::", 0), family=socket.AF_INET6, dualstack_ipv6=True
    ) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5.0):
            pass  # reached: the listener answers IPv4
        assert reaches_listener(
            "127.0.0.1", port, bind_host="::", bind_port=port, dual_stack=True
        )
