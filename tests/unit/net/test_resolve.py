# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""resolve_ips(): the addresses getaddrinfo gives, scoped ones kept apart."""

from __future__ import annotations

import socket

import pytest

from appinfra.net import resolve_ips
from appinfra.net.address import ip_of


def _info(*sockaddr: object) -> tuple[object, ...]:
    """One getaddrinfo result with *sockaddr*."""
    family = socket.AF_INET6 if len(sockaddr) == 4 else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, "", sockaddr)


def test_a_link_local_address_keeps_its_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    infos = [_info("fe80::1234", 0, 0, 2), _info("fe80::1234", 0, 0, 3)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: infos)

    assert resolve_ips("gpu-box") == {"fe80::1234%2", "fe80::1234%3"}


def test_an_unscoped_address_is_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    infos = [_info("127.0.0.1", 0), _info("::1", 0, 0, 0)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: infos)

    assert resolve_ips("localhost") == {"127.0.0.1", "::1"}


@pytest.mark.parametrize(
    ("sockaddr", "ip"),
    [
        (("127.0.0.1", 8000), "127.0.0.1"),
        (("::1", 8000, 0, 0), "::1"),
        (("fe80::1234", 8000, 0, 2), "fe80::1234%2"),
    ],
)
def test_a_socket_address_gives_its_ip_with_its_scope(
    sockaddr: tuple[object, ...], ip: str
) -> None:
    assert ip_of(sockaddr) == ip
