"""Whether a host name or address is this machine (STO-25).

SSH-based storage that connects back to the server itself would serve the
server's own files with whatever the SSH account can read, bypassing the
local-root allow-list (STO-24). These checks recognise loopback and
unspecified addresses in every spelling a resolver accepts (``127.1``,
``2130706433``, ``0x7f000001``, ``::ffff:127.0.0.1``, ``[::1]``), the
``localhost`` names, this machine's host name and its addresses, and names
that resolve to any of them. A name is resolved once per process; one that
does not resolve is not this machine (a connection to it would fail).
"""

from __future__ import annotations

import ipaddress
import socket
from functools import lru_cache

__all__ = ["is_this_machine"]

_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _address(host: str) -> Address | None:
    """``host`` as an IP address, in any form ``inet_aton`` or ``inet_pton`` takes."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def _local_address(address: Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _local_address(address.ipv4_mapped)
        return address.is_loopback or address.is_unspecified
    return address.is_loopback or address in _THIS_NETWORK


@lru_cache(maxsize=256)
def _resolve(host: str) -> frozenset[Address]:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return frozenset()
    found: set[Address] = set()
    for info in infos:
        address = _address(str(info[4][0]).split("%", 1)[0])
        if address is not None:
            found.add(address)
    return frozenset(found)


@lru_cache(maxsize=1)
def _own() -> tuple[frozenset[str], frozenset[Address]]:
    name = socket.gethostname().lower().rstrip(".")
    return frozenset({name, name.split(".", 1)[0]}), _resolve(name)


def is_this_machine(host: str) -> bool:
    """Whether ``host`` (a name or address, maybe in brackets) reaches this machine.

    Args:
        host: a host name, an IPv4 or IPv6 address, or ``[IPv6]``.
    """
    host = host.strip().removeprefix("[").removesuffix("]").split("%", 1)[0]
    name = host.lower().rstrip(".")
    if not name:
        return False
    if name in _LOCAL_NAMES or name.endswith(".localhost"):
        return True
    names, own_addresses = _own()
    if name in names:
        return True
    address = _address(name)
    addresses = frozenset({address}) if address is not None else _resolve(name)
    return any(_local_address(a) or a in own_addresses for a in addresses)
