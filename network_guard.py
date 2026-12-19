"""
In-process guard that refuses outbound network access, for offline tests and replay.

While active, DNS lookups of non-loopback hosts and connections to non-loopback
addresses raise NetworkBlockedError. It covers everything that goes through
Python's socket module (requests, httpx, urllib); it is not an OS-level sandbox.
"""

from __future__ import annotations

import contextlib
import ipaddress
import socket
from typing import Any, Iterator


class NetworkBlockedError(RuntimeError):
    """
    An outbound network call was attempted while the guard was active.

    Deliberately not an OSError: HTTP clients and the agent treat OSError as an
    upstream outage, which would hide the attempt instead of failing the test.
    """


def _is_loopback(host: Any) -> bool:
    if host in (None, "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


@contextlib.contextmanager
def network_blocked() -> Iterator[None]:
    """Block outbound network access for the duration of the block; safe to nest."""
    original_getaddrinfo = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_loopback(host):
            raise NetworkBlockedError(f"network access is blocked: DNS lookup of {host!r}")
        return original_getaddrinfo(host, *args, **kwargs)

    def check_address(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(address[0]):
            raise NetworkBlockedError(f"network access is blocked: connection to {address!r}")

    def guarded_connect(sock: socket.socket, address: Any) -> None:
        check_address(sock, address)
        return original_connect(sock, address)

    def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
        check_address(sock, address)
        return original_connect_ex(sock, address)

    socket.getaddrinfo = guarded_getaddrinfo
    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex
    try:
        yield
    finally:
        socket.getaddrinfo = original_getaddrinfo
        socket.socket.connect = original_connect
        socket.socket.connect_ex = original_connect_ex
