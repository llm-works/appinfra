# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Whether an address reaches a given listener, compared by resolved IP."""

from __future__ import annotations

import socket
from ipaddress import ip_address

# Wildcard bind -> whether it answers on IPv6 addresses (else IPv4); "" binds both
_WILDCARD_V6 = {"0.0.0.0": False, "::": True}
# A connect to a wildcard reaches the loopback of its own IP version
_LOOPBACK = {"0.0.0.0": "127.0.0.1", "::": "::1"}


def resolve_ips(host: str) -> set[str]:
    """Return the IP addresses *host* resolves to; empty if it does not resolve."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return set()
    return {str(info[4][0]) for info in infos}


def is_local_ip(ip: str) -> bool:
    """Return whether *ip* is an address of this machine, probed by binding a
    socket to it; wrong where ip_nonlocal_bind lets any address be bound."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((ip, 0))
    except OSError:
        return False
    return True


def _plain(ip: str) -> str:
    """Return *ip*, an IPv4-mapped IPv6 address (::ffff:a.b.c.d) as IPv4."""
    mapped = getattr(ip_address(ip), "ipv4_mapped", None)
    return ip if mapped is None else str(mapped)


def reaches_listener(
    host: str, port: int, *, bind_host: str, bind_port: int, dual_stack: bool = False
) -> bool:
    """Return whether connecting to *host*:*port* reaches a listener bound to
    *bind_host*:*bind_port*.

    A *host* that does not resolve reaches nothing. *bind_port* is the port
    actually bound, not 0. A bind to 0.0.0.0 answers on every local IPv4
    address, :: on every local IPv6 one, and on IPv4 ones too with
    *dual_stack* (IPV6_V6ONLY off, as socket.create_server(dualstack_ipv6=True)
    binds it), "" on both; a connect to 0.0.0.0 or :: reaches the loopback of
    its IP version.
    """
    if port != bind_port:
        return False
    ips = {_plain(_LOOPBACK.get(ip, ip)) for ip in resolve_ips(host)}
    if bind_host == "" or (bind_host == "::" and dual_stack):
        return any(is_local_ip(ip) for ip in ips)
    if bind_host in _WILDCARD_V6:
        v6 = _WILDCARD_V6[bind_host]
        return any((":" in ip) == v6 and is_local_ip(ip) for ip in ips)
    return bool(ips & {_plain(ip) for ip in resolve_ips(bind_host)})
