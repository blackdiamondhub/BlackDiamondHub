"""LAN-only: who may talk to the MCP listener at all.

The token is the security boundary; these rules shrink the attack surface:

* the peer (``REMOTE_ADDR``: daphne-mcp trusts no forwarding headers, so it is
  the real TCP peer) must be in ``MCP_ALLOWED_NETS`` (the two lodge LANs), which
  leaves out the app subnet, docker bridges and loopback;
* never the host itself: host-networked apps (``network=lan``, e.g. voice)
  share its addresses, so every local address is refused (``MCP_DENY_OWN``);
* the Host header must pass ``ALLOWED_HOSTS`` (DNS rebinding);
* any ``Origin`` must be in ``MCP_ALLOWED_ORIGINS`` (empty: browsers refused;
  Copilot CLI sends none).
"""
import ipaddress
import threading
import time

from django.conf import settings
from django.core.exceptions import DisallowedHost

OWN_TTL = 60.0
FIB_TRIE = "/proc/net/fib_trie"
IF_INET6 = "/proc/net/if_inet6"

_lock = threading.Lock()
_own = {"at": 0.0, "addrs": frozenset()}
_nets = {"raw": None, "nets": ()}


def allowed_nets():
    raw = tuple(getattr(settings, "MCP_ALLOWED_NETS", ()) or ())
    if _nets["raw"] != raw:
        nets = []
        for item in raw:
            try:
                nets.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                continue
        _nets.update(raw=raw, nets=tuple(nets))
    return _nets["nets"]


def _read(path):
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def parse_fib_trie(text):
    """Local IPv4 addresses: a ``|-- <ip>`` line followed by ``/32 host LOCAL``."""
    out, last = set(), None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|--"):
            last = stripped[3:].strip()
        elif "/32 host LOCAL" in stripped and last:
            try:
                out.add(ipaddress.ip_address(last))
            except ValueError:
                pass
    return out


def parse_if_inet6(text):
    out = set()
    for line in text.splitlines():
        parts = line.split()
        if parts and len(parts[0]) == 32:
            try:
                out.add(ipaddress.IPv6Address(int(parts[0], 16)))
            except ValueError:
                pass
    return out


def own_addresses(now=None):
    now = time.monotonic() if now is None else now
    with _lock:
        if now - _own["at"] < OWN_TTL and _own["at"]:
            return _own["addrs"]
    addrs = frozenset(parse_fib_trie(_read(FIB_TRIE)) | parse_if_inet6(_read(IF_INET6)))
    with _lock:
        _own.update(at=now, addrs=addrs)
    return addrs


def reset():
    with _lock:
        _own.update(at=0.0, addrs=frozenset())
    _nets.update(raw=None, nets=())


def peer(request):
    raw = (request.META.get("REMOTE_ADDR") or "").strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def check(request):
    """Why ``request`` may not reach MCP, or "" when it may."""
    ip = peer(request)
    if ip is None:
        return "no peer address"
    if getattr(settings, "MCP_DENY_OWN", True):
        if ip.is_loopback or ip.is_unspecified or ip in own_addresses():
            return "the hub's own address"
    if not any(ip.version == net.version and ip in net for net in allowed_nets()):
        return "peer not in MCP_ALLOWED_NETS"
    try:
        request.get_host()
    except DisallowedHost:
        return "host not allowed"
    origin = request.META.get("HTTP_ORIGIN")
    if origin is not None and origin not in (getattr(settings, "MCP_ALLOWED_ORIGINS", ()) or ()):
        return "origin not allowed"
    return ""
