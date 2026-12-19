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


_LOCAL_V4 = ["127.0.0.1", "127.0.1.1", "0.0.0.0", "10.0.0.5", "gpu-box"]
_LOCAL_V6 = ["::1", "::"]


@pytest.mark.parametrize("host", ["localhost", *_LOCAL_V4, *_LOCAL_V6])
def test_an_empty_bind_answers_on_every_local_address(host: str) -> None:
    assert reaches_listener(host, 8000, bind_host="", bind_port=8000)


@pytest.mark.parametrize("host", ["localhost", *_LOCAL_V4])
def test_an_ipv4_wildcard_answers_on_local_ipv4_addresses(host: str) -> None:
    assert reaches_listener(host, 8000, bind_host="0.0.0.0", bind_port=8000)


@pytest.mark.parametrize("host", ["localhost", *_LOCAL_V6])
def test_an_ipv6_wildcard_answers_on_local_ipv6_addresses(host: str) -> None:
    assert reaches_listener(host, 8000, bind_host="::", bind_port=8000)


@pytest.mark.parametrize("host", ["localhost", *_LOCAL_V4, *_LOCAL_V6])
def test_a_dual_stack_ipv6_wildcard_answers_on_every_local_address(host: str) -> None:
    assert reaches_listener(host, 8000, bind_host="::", bind_port=8000, dual_stack=True)


@pytest.mark.parametrize("host", _LOCAL_V6)
def test_dual_stack_does_not_widen_an_ipv4_wildcard(host: str) -> None:
    assert not reaches_listener(
        host, 8000, bind_host="0.0.0.0", bind_port=8000, dual_stack=True
    )


@pytest.mark.parametrize(
    ("host", "bind_host"),
    [*((h, "0.0.0.0") for h in _LOCAL_V6), *((h, "::") for h in _LOCAL_V4)],
)
def test_a_wildcard_does_not_answer_on_the_other_ip_version(
    host: str, bind_host: str
) -> None:
    assert not reaches_listener(host, 8000, bind_host=bind_host, bind_port=8000)


@pytest.mark.parametrize(
    ("bind_host", "host"),
    [
        ("0:0:0:0:0:0:0:0", "::1"),  # :: written out: still the IPv6 wildcard
        ("0000::0000", "::1"),
        ("0:0:0:0:0:0:0:1", "::1"),  # ::1 written out: still that address only
        ("::ffff:0.0.0.0", "127.0.0.1"),  # 0.0.0.0, mapped: the IPv4 wildcard
    ],
)
def test_a_bind_address_is_read_by_value_not_spelling(
    bind_host: str, host: str
) -> None:
    assert reaches_listener(host, 8000, bind_host=bind_host, bind_port=8000)


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("localhost", 8100),  # another port
        ("10.0.0.9", 8000),  # another machine, same port number
        ("no-such-host", 8000),  # does not resolve
    ],
)
def test_other_addresses_do_not_reach_a_wildcard_bind(host: str, port: int) -> None:
    assert not reaches_listener(host, port, bind_host="0.0.0.0", bind_port=8000)


@pytest.mark.parametrize(
    ("host", "bind_host", "reached"),
    [
        ("localhost", "127.0.0.1", True),
        ("127.0.0.1", "localhost", True),
        ("0.0.0.0", "127.0.0.1", True),  # connecting to 0.0.0.0 reaches loopback
        ("::", "::1", True),
        ("0.0.0.0", "::1", False),  # connecting to 0.0.0.0 reaches IPv4 loopback only
        ("::", "127.0.0.1", False),  # connecting to :: reaches IPv6 loopback only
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
    assert reaches_listener(host, 8000, bind_host=bind_host, bind_port=8000) is reached
