# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import socket
from collections.abc import Iterator

import pytest
from coa_local_aws.guard import ExternalNetworkError, block_external_network, is_local_host

pytestmark = pytest.mark.unit


@pytest.fixture
def guarded() -> Iterator[None]:
    restore = block_external_network()
    yield
    restore()


@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.10", "::1", "[::1]", "::1%lo", "localhost", "LOCALHOST"])
def test_loopback_names_are_local(host: str) -> None:
    assert is_local_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "",
        None,
        "0.0.0.0",
        "192.0.2.1",
        "sts.amazonaws.com",
        "localhost.example.com",
        "fe80::1%eth0",
        "[2001:db8::1]",
        "localhost%evil.example",
        "127.0.0.1%x.evil.example",
    ],
)
def test_other_hosts_are_not_local(host: str | None) -> None:
    assert not is_local_host(host)


@pytest.mark.usefixtures("guarded")
def test_connect_to_a_public_address_is_refused_before_any_packet() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock, pytest.raises(ExternalNetworkError):
        sock.settimeout(1)
        sock.connect(("192.0.2.1", 443))


@pytest.mark.usefixtures("guarded")
def test_connect_ex_and_name_lookup_are_refused() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock, pytest.raises(ExternalNetworkError):
        sock.connect_ex(("192.0.2.1", 443))
    with pytest.raises(ExternalNetworkError):
        socket.getaddrinfo("sts.coa-local-aws.invalid", 443)
    with pytest.raises(ExternalNetworkError):
        socket.create_connection(("sts.coa-local-aws.invalid", 443), timeout=1)


@pytest.mark.usefixtures("guarded")
def test_datagrams_and_legacy_lookups_are_refused() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        with pytest.raises(ExternalNetworkError):
            sock.sendto(b"x", ("192.0.2.1", 53))
        with pytest.raises(ExternalNetworkError):
            sock.sendto(b"x", 0, ("192.0.2.1", 53))
        with pytest.raises(ExternalNetworkError):
            sock.sendmsg([b"x"], [], 0, ("192.0.2.1", 53))
    for lookup in (socket.gethostbyname, socket.gethostbyname_ex, socket.gethostbyaddr):
        with pytest.raises(ExternalNetworkError):
            lookup("sts.amazonaws.com")
    with pytest.raises(ExternalNetworkError):
        socket.getnameinfo(("192.0.2.1", 443), 0)


@pytest.mark.usefixtures("guarded")
def test_only_loopback_listeners_can_bind() -> None:
    for host in ("0.0.0.0", ""):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock, pytest.raises(ExternalNetworkError):
            sock.bind((host, 0))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.sendto(b"x", sock.getsockname())


@pytest.mark.usefixtures("guarded")
def test_guarded_calls_keep_their_own_argument_errors() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, pytest.raises(TypeError):
        sock.sendto(b"x")  # type: ignore[call-overload]


@pytest.mark.usefixtures("guarded")
def test_loopback_connections_still_work() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass


_METHODS = ("connect", "connect_ex", "sendto", "sendmsg", "bind")
_FUNCTIONS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo")


def _patched_names() -> dict[str, object]:
    current = {f"socket.socket.{name}": getattr(socket.socket, name) for name in _METHODS}
    return current | {f"socket.{name}": getattr(socket, name) for name in _FUNCTIONS}


def test_the_guard_replaces_every_name_and_restore_puts_each_back() -> None:
    originals = _patched_names()
    restore = block_external_network()
    installed = _patched_names()
    restore()
    assert all(installed[name] is not originals[name] for name in originals)
    assert _patched_names() == originals


def _ipv6_loopback_available() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
    except OSError:
        return False
    return True


needs_ipv6 = pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 support")
needs_ipv6_loopback = pytest.mark.skipif(not _ipv6_loopback_available(), reason="no IPv6 loopback address")


@needs_ipv6
@pytest.mark.usefixtures("guarded")
def test_ipv6_connect_to_a_public_address_is_refused() -> None:
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock, pytest.raises(ExternalNetworkError):
        sock.connect(("2001:db8::1", 443, 0, 0))


@needs_ipv6
@pytest.mark.usefixtures("guarded")
def test_ipv6_wildcard_listeners_are_refused() -> None:
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock, pytest.raises(ExternalNetworkError):
        sock.bind(("::", 0))


@needs_ipv6_loopback
@pytest.mark.usefixtures("guarded")
def test_ipv6_loopback_listeners_can_bind() -> None:
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
        sock.bind(("::1", 0))
