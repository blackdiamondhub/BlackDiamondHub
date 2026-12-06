"""Who may send ``gateway.*`` ops: only the hub's gateway.

The gateway has its own credential (``bdhgw1_...``), which the supervisor
mints and keeps; the hub only ever sees its sha256 (the verifier), fetched
from the supervisor's ``GET /gateway`` every REFRESH seconds. A verifier is
honoured for at most MAX_AGE seconds after the last successful fetch, so a
rotated token stops working within a minute even if the supervisor can't be
asked; while it can't, reports get 503 + Retry-After and the gateway resends
the same bytes later.

The request must also come from the gateway's own address on the hub side
of the egress network (the supervisor reports it; 10.213.255.254). Proxy
headers are ignored: REMOTE_ADDR is the TCP peer on the broker port.
"""
import hashlib
import hmac
import logging
import threading
import time

from broker import supervisor

log = logging.getLogger(__name__)

PREFIX = "bdhgw1_"
REFRESH = 30.0
MAX_AGE = 60.0
RETRY_AFTER = 30

_lock = threading.Lock()
_cache = {"at": None, "info": None}

# Outcomes of check().
OK, NO_TOKEN, FORBIDDEN, UNAVAILABLE = "ok", "no_token", "forbidden", "unavailable"


def _fetch():
    info = supervisor.request("GET", "/gateway", timeout=supervisor.QUICK_TIMEOUT)
    return info if isinstance(info, dict) else None


def gateway_info(now=None):
    """The supervisor's last ``GET /gateway`` answer, refreshed every REFRESH
    seconds and trusted for MAX_AGE after the last good one; None when there is
    nothing fresh enough (or the supervisor is too old to have a gateway)."""
    now = time.monotonic() if now is None else now
    with _lock:
        at, info = _cache["at"], _cache["info"]
    if at is not None and now - at < REFRESH:
        return info
    try:
        fresh = _fetch()
    except supervisor.SupervisorError as exc:
        log.info("gateway verifier not refreshed: %s", type(exc).__name__)
        fresh = None
    if fresh is not None:
        with _lock:
            _cache["at"], _cache["info"] = now, fresh
        return fresh
    if at is not None and now - at < MAX_AGE:
        return info
    return None


def forget():
    with _lock:
        _cache["at"] = _cache["info"] = None


def check(remote_addr, token, now=None):
    """OK, NO_TOKEN, FORBIDDEN or UNAVAILABLE (no verifier fresh enough)."""
    if not token:
        return NO_TOKEN
    if not token.startswith(PREFIX):
        return FORBIDDEN
    info = gateway_info(now)
    if info is None:
        return UNAVAILABLE
    verifier = info.get("verifier") or ""
    address = info.get("address") or ""
    if not verifier or not address:
        return UNAVAILABLE if not verifier else FORBIDDEN
    if remote_addr != address:
        return FORBIDDEN
    digest = hashlib.sha256(token.encode()).hexdigest()
    return OK if hmac.compare_digest(digest, verifier) else FORBIDDEN
