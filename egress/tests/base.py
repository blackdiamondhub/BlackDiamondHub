"""Shared helpers for the connection report tests."""
import hashlib
import re
import time
from contextlib import contextmanager
from unittest import mock

from egress import auth

GW_ADDR = "10.213.255.254"
GW_TOKEN = "bdhgw1_" + "a" * 43
VERIFIER = hashlib.sha256(GW_TOKEN.encode()).hexdigest()
DIGEST = "sha256:" + "d" * 64


def info(**over):
    data = {"verifier": VERIFIER, "epoch": 1, "address": GW_ADDR, "digest": DIGEST, "rev": "abc",
            "state": "running", "running_verifier_matches": True,
            "dns_isolation": {"state": "ok", "detail": "", "effective": ["hardened"], "layers": {"hardened": "ok"},
                              "subjects": ["none"], "checked": 1, "seconds": 2}}
    data.update(over)
    return data


@contextmanager
def gateway(answer=None, error=None):
    """The supervisor's ``GET /gateway`` answers ``answer`` (or raises ``error``)."""
    auth.forget()

    def fetch():
        if error is not None:
            raise error
        return info() if answer is None else answer

    with mock.patch.object(auth, "_fetch", side_effect=fetch) as m:
        yield m
    auth.forget()


def row(host="api.example.net", app="weather", **over):
    # A global address: the hub, like the gateway, refuses an ok row whose peer isn't one.
    now = int(time.time())
    r = {"hour": now // 3600, "app": app, "install": "0123456789abcdef", "version": "1.0.0", "digest": DIGEST,
         "kind": "connect", "host": host, "sni": host, "port": 443, "outcome": "ok", "addrs": ["93.184.215.14"],
         "conns": 3, "up": 2100, "down": 48000, "first": now - 30, "last": now - 5, "mismatch": False, "ech": False}
    r.update(over)
    return r


_seq = [0]


def envelope(rows=(), boot="b" * 32, seq=None, **over):
    if seq is None:
        _seq[0] += 1
        seq = _seq[0]
    env = {"v": 1, "boot": boot, "seq": seq, "sealed_at": int(time.time()), "rev": "abc", "overflow": 0,
           "spill": {"conns": 0, "up": 0, "down": 0}, "lost": [], "stats": {"keys": len(rows)}, "paused": False,
           "rows": list(rows)}
    env.update(over)
    return env


# Spec section 1 (CONNECT is the method name; "Didn't connect" is the spec's own label), plus the role and
# place words the hub never uses.
WORDS = re.compile(r"\b(egress|gateway|SNI|TLS|registrable|eTLD|DNS|ports?|prox(y|ies)|(?-i:CONNECT)|"
                   r"resolve[sd]?|baseline|"
                   r"catalog|rollups?|containers?|Docker|supervisor|owners?|staff|dashboards?|sites?)\b", re.I)
TIMES = re.compile(r"\d{4}-\d\d-\d\dT|\d\s?(am|pm)\b|\b\d+ (min|mins|minutes?|hours?) ago\b")
