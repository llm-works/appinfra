# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Whether an address reaches a given listener, compared by resolved IP."""

from __future__ import annotations

import socket

# Addresses that mean "every local address": as a bind, all of them; as a
# connect target, this machine
_WILDCARDS = frozenset({"0.0.0.0", "::", ""})
_LOOPBACK = frozenset({"127.0.0.1", "::1"})


def resolve_ips(host: str) -> set[str]:
    """Return the IP addresses *host* resolves to; empty if it does not resolve."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return set()
    return {str(info[4][0]) for info in infos}


def is_local_ip(ip: str) -> bool:
    """Return whether *ip* is an address of this machine."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    # Only a local address can be bound (unless ip_nonlocal_bind is set)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((ip, 0))
    except OSError:
        return False
    return True


def reaches_listener(host: str, port: int, bind_host: str, bind_port: int) -> bool:
    """Return whether connecting to *host*:*port* reaches a listener bound to
    *bind_host*:*bind_port*.

    *bind_port* is the port actually bound, not 0. A wildcard bind (0.0.0.0,
    ::, "") answers on every local address, of either family; a connect to
    0.0.0.0 or :: is taken as loopback.
    """
    if port != bind_port:
        return False
    ips = resolve_ips(host)
    if ips & _WILDCARDS:
        ips = (ips - _WILDCARDS) | _LOOPBACK
    if bind_host in _WILDCARDS:
        return any(is_local_ip(ip) for ip in ips)
    return bool(ips & resolve_ips(bind_host))
