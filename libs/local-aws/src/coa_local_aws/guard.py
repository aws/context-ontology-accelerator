# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Refuse Python-level socket traffic and name lookups that would leave this host.

Covers connect, connect_ex, sendto, sendmsg and bind on ``socket.socket``, and getaddrinfo, gethostbyname(_ex),
gethostbyaddr and getnameinfo. Native extensions that open sockets in C (grpcio, aiodns/c-ares) and proxies set by
code at runtime bypass it. So do child processes: a subprocess (a Python child, the ``aws`` CLI,
``pytester.runpytest_subprocess``) inherits the lane's hermetic environment and fake credentials, but not this
guard. For a hard boundary run in a network namespace with loopback up, e.g.
``unshare -rn sh -c 'ip link set lo up && make test-local-integ'``.

Usable on its own (no moto, no AWS): ``restore = block_external_network()`` ... ``restore()``.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from typing import Any

_IP_FAMILIES = frozenset({socket.AF_INET, socket.AF_INET6})
_METHODS = ("connect", "connect_ex", "sendto", "sendmsg", "bind")
_HOST_LOOKUPS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr")
LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


class ExternalNetworkError(RuntimeError):
    """Raised instead of opening a connection to a non-loopback address.

    A RuntimeError, not an OSError, so HTTP clients cannot retry it or wrap it as a transient connection failure.
    """


def is_local_host(host: object) -> bool:
    """Whether ``host`` names this machine: a loopback IP literal or a localhost alias.

    A ``%zone`` suffix is accepted only as part of an IPv6 literal (``ipaddress`` parses it), never on a hostname.
    """
    if not isinstance(host, str) or not host:
        return False
    name = host.lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if name in LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _check_address(family: int, address: Any, action: str = "a connection to") -> None:
    if family == getattr(socket, "AF_UNIX", None):
        return
    host = address[0] if isinstance(address, tuple) and address else address
    if not is_local_host(host):
        raise ExternalNetworkError(f"blocked {action} {address!r}: only loopback is allowed")


def _check_name(host: Any) -> None:
    lookup = host.decode() if isinstance(host, bytes) else host
    if lookup is not None and not is_local_host(lookup):
        raise ExternalNetworkError(f"blocked a name lookup for {lookup!r}: only loopback is allowed")


def _guarded_methods(original: dict[str, Callable[..., Any]]) -> dict[str, Callable[..., Any]]:

    def connect(self: socket.socket, address: Any) -> Any:
        _check_address(self.family, address)
        return original["connect"](self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        _check_address(self.family, address)
        return original["connect_ex"](self, address)

    def sendto(self: socket.socket, data: Any, *args: Any) -> Any:
        if args:
            _check_address(self.family, args[-1], "a datagram to")
        return original["sendto"](self, data, *args)

    def sendmsg(self: socket.socket, buffers: Any, *args: Any) -> Any:
        if len(args) >= 3 and args[2] is not None:
            _check_address(self.family, args[2], "a datagram to")
        return original["sendmsg"](self, buffers, *args)

    def bind(self: socket.socket, address: Any) -> Any:
        if self.family in _IP_FAMILIES:
            _check_address(self.family, address, "a listener on")
        return original["bind"](self, address)

    return {"connect": connect, "connect_ex": connect_ex, "sendto": sendto, "sendmsg": sendmsg, "bind": bind}


def _guarded_functions(original: dict[str, Callable[..., Any]]) -> dict[str, Callable[..., Any]]:
    def by_host(name: str) -> Callable[..., Any]:
        def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
            _check_name(host)
            return original[name](host, *args, **kwargs)

        return lookup

    def getnameinfo(sockaddr: Any, flags: int) -> Any:
        _check_name(sockaddr[0])
        return original["getnameinfo"](sockaddr, flags)

    guarded = {name: by_host(name) for name in _HOST_LOOKUPS}
    guarded["getnameinfo"] = getnameinfo
    return guarded


def block_external_network() -> Callable[[], None]:
    """Install the loopback-only guard on ``socket``; return a function that undoes it."""
    methods = {name: getattr(socket.socket, name) for name in _METHODS}
    functions = {name: getattr(socket, name) for name in (*_HOST_LOOKUPS, "getnameinfo")}
    for name, func in _guarded_methods(methods).items():
        setattr(socket.socket, name, func)
    for name, func in _guarded_functions(functions).items():
        setattr(socket, name, func)

    def restore() -> None:
        for name, func in methods.items():
            setattr(socket.socket, name, func)
        for name, func in functions.items():
            setattr(socket, name, func)

    return restore
