"""The device write gate (plan §6.1): the only device addresses the hub may write to.

``BDH_DEVICE_WRITE_HOSTS`` is a comma list of exact ``host:port`` pairs. Empty, the default and the value
on every deployed hub, denies every device write. Anything that isn't an exact pair (``*``, a CIDR, a
port range, a name that resolves to more than one address, or to none) closes the whole gate and logs an
error: a typo never opens it wider than intended.

It is checked inside the in-hub handoff, against the live session's actual peer, at the moment of the
write (``transport.InHubEsphome``), so no approval, mapping or UI path can get past it. The claim also
checks :func:`is_open` so a send that is plainly blocked never takes a cap reservation.
"""
import ipaddress
import logging
import socket
import threading

from django.conf import settings

log = logging.getLogger(__name__)

_cache = {}
_cache_lock = threading.Lock()


class GateError(ValueError):
    pass


def _resolve(host):
    """``host``'s one address (an IP literal, or a name that resolves to exactly one)."""
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    if not host or any(c in host for c in "*/?,[]") or host.startswith("-"):
        raise GateError(f"not an exact host: {host!r}")
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise GateError(f"{host!r} doesn't resolve ({type(exc).__name__})") from None
    addrs = {ipaddress.ip_address(info[4][0]) for info in infos}
    if len(addrs) != 1:
        raise GateError(f"{host!r} resolves to {len(addrs)} addresses; name exactly one")
    return addrs.pop()


def parse(raw):
    """``frozenset({(ip, port)})`` from the setting's value; raises :class:`GateError`."""
    out = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        host, sep, port = item.rpartition(":")
        if not sep or not host or not port.isdigit():
            raise GateError(f"not host:port: {item!r}")
        port = int(port)
        if not 0 < port < 65536:
            raise GateError(f"bad port: {item!r}")
        out.add((str(_resolve(host)), port))
    return frozenset(out)


def allowed_peers():
    """The pairs the gate allows now (empty: closed). Parsed once per setting value."""
    raw = getattr(settings, "BDH_DEVICE_WRITE_HOSTS", "") or ""
    with _cache_lock:
        if raw in _cache:
            return _cache[raw]
    try:
        peers = parse(raw)
    except GateError as exc:
        log.error("BDH_DEVICE_WRITE_HOSTS is invalid (%s): device writes stay off", exc)
        peers = frozenset()
    with _cache_lock:
        _cache[raw] = peers
    return peers


def is_open():
    return bool(allowed_peers())


def allows(peer):
    """Whether the gate allows a write to ``peer`` (``(host, port)`` as the socket reports it)."""
    if not peer or len(peer) < 2:
        return False
    try:
        ip = ipaddress.ip_address(str(peer[0]).split("%", 1)[0])
        port = int(peer[1])
    except (TypeError, ValueError):
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return (str(ip), port) in allowed_peers()


def describe():
    """``"off"`` or ``"on (<n> hosts)"``, for ``appliance_bindings --check`` and ``/healthz``."""
    n = len(allowed_peers())
    return f"on ({n} host{'s' if n != 1 else ''})" if n else "off"
