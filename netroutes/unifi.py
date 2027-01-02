"""A UniFi Network console, reached only at the address in site.toml and only over a pinned certificate.

The console's certificate is self-signed, so it is pinned instead of verified: ``assert_fingerprint``
(SHA-256 of the DER certificate, saved by an admin on Settings -> Network routes) is checked by urllib3
during the TLS handshake, before a single request byte (and so the API key) is written. No proxy is
used (a plain ``HTTPSConnectionPool``, never the environment's), redirects are never followed (a 3xx is
an error: the redirect target gets nothing), nothing is retried, and every wait is bounded.

Errors are :class:`UnifiError` with a short code only (``tls_pin_mismatch``, ``unifi_unreachable``,
``unifi_timeout``, ``unifi_auth``, ``unifi_http_<status>``, ``unifi_schema``): never the response body,
a header or the key. ``maybe_sent`` says whether the console may have acted on a write.
"""
import hashlib
import json
import re
import socket
import ssl
import time

import urllib3
from django.views.decorators.debug import sensitive_variables
from urllib3.exceptions import (
    ConnectTimeoutError,
    HTTPError,
    NewConnectionError,
    ProtocolError,
    ReadTimeoutError,
    SSLError,
)

CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 8.0
MAX_BODY = 2 * 1024 * 1024
V2 = "/proxy/network/v2/api/site/default"
LEGACY = "/proxy/network/api/s/default"
TV_DEV_CAT = 47  # UniFi's fingerprint category "Smart TV" (every Sun Peaks TV; plugs are 53, Sonos 52)
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
MIN_LEFT = 0.5  # seconds: below this a request isn't started at all
FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")
HOST_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){3}|[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9-]{1,63})*")


class UnifiError(Exception):
    def __init__(self, code, maybe_sent=False):
        super().__init__(code)
        self.code = code
        self.maybe_sent = maybe_sent


def normal_fingerprint(text):
    """``aa:bb:..`` or ``aabb..`` (any case) -> 64 lowercase hex digits, or None."""
    if not isinstance(text, str):
        return None
    fp = text.strip().lower().replace(":", "")
    return fp if FINGERPRINT_RE.fullmatch(fp) else None


def read_fingerprint(host, port=443, timeout=CONNECT_TIMEOUT):
    """SHA-256 of the certificate ``host`` presents now. A bare handshake: no request, no key."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                der = tls.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError):
        raise UnifiError("unifi_unreachable") from None
    return hashlib.sha256(der).hexdigest()


class Console:
    """One console at ``host`` (from site.toml) with the pinned ``fingerprint`` and the ``key``."""

    @sensitive_variables("key")
    def __init__(self, host, fingerprint, key, *, port=443, connect_timeout=CONNECT_TIMEOUT,
                 read_timeout=READ_TIMEOUT, deadline=None):
        if not isinstance(host, str) or not HOST_RE.fullmatch(host):
            raise UnifiError("unifi_config")
        fp = normal_fingerprint(fingerprint)
        if fp is None or not isinstance(key, str) or not key:
            raise UnifiError("unifi_config")
        self._key = key
        self._connect, self._read = connect_timeout, read_timeout
        #: ``time.monotonic()`` by which every request must be done (None: only the per-request bounds).
        self.deadline = deadline
        self._pool = urllib3.HTTPSConnectionPool(
            host, port, maxsize=1, block=False, retries=False, cert_reqs="CERT_NONE", assert_hostname=False,
            assert_fingerprint=fp, timeout=urllib3.Timeout(connect=connect_timeout, read=read_timeout))

    def _timeout(self):
        """This request's bounds: the defaults, cut to what is left of the deadline. With too little left
        it isn't started (``unifi_timeout``, nothing sent)."""
        if self.deadline is None:
            return urllib3.Timeout(connect=self._connect, read=self._read)
        left = self.deadline - time.monotonic()
        if left < MIN_LEFT:
            raise UnifiError("unifi_timeout")
        return urllib3.Timeout(connect=min(self._connect, left), read=min(self._read, left))

    def close(self):
        self._pool.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def request(self, method, path, body=None):
        """The parsed JSON answer of one request. Raises :class:`UnifiError`."""
        write = method not in ("GET", "HEAD")
        timeout = self._timeout()
        headers = {"X-API-KEY": self._key, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        try:
            resp = self._pool.urlopen(method, path, body=data, headers=headers, redirect=False, retries=False,
                                      preload_content=False, assert_same_host=True, timeout=timeout)
        except SSLError as exc:
            # The pin is checked in the handshake: nothing was sent.
            raise UnifiError("tls_pin_mismatch" if "ingerprint" in str(exc) else "unifi_tls") from None
        except (ConnectTimeoutError, NewConnectionError):
            raise UnifiError("unifi_unreachable") from None
        except ReadTimeoutError:
            raise UnifiError("unifi_timeout", maybe_sent=write) from None
        except (ProtocolError, HTTPError, OSError):
            raise UnifiError("unifi_unreachable" if not write else "unifi_lost", maybe_sent=write) from None
        try:
            raw = resp.read(MAX_BODY + 1, decode_content=True)
        except (ReadTimeoutError, ProtocolError, HTTPError, OSError):
            raise UnifiError("unifi_timeout", maybe_sent=write) from None
        finally:
            resp.release_conn()
        status = resp.status
        if status in (401, 403):
            raise UnifiError("unifi_auth")
        if not 200 <= status < 300:
            # A 3xx is never followed; a 5xx on a write may still have been applied.
            raise UnifiError(f"unifi_http_{status}", maybe_sent=write and status >= 500)
        if len(raw) > MAX_BODY:
            raise UnifiError("unifi_schema", maybe_sent=write)
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise UnifiError("unifi_schema", maybe_sent=write) from None

    # --- the calls this module makes -----------------------------------------------------------

    def traffic_routes(self):
        data = self.request("GET", f"{V2}/trafficroutes")
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            raise UnifiError("unifi_schema")
        return data

    def put_traffic_route(self, route):
        return self.request("PUT", f"{V2}/trafficroutes/{route['_id']}", route)

    def vpn_connections(self):
        data = self.request("GET", f"{V2}/vpn/connections")
        conns = data.get("connections") if isinstance(data, dict) else None
        if not isinstance(conns, list):
            raise UnifiError("unifi_schema")
        return [c for c in conns if isinstance(c, dict)]

    def clients(self):
        """Clients the console knows now (legacy ``stat/sta``): ``[{name, mac, ip, type, uplink, network_id,
        tv}]``. ``tv`` is UniFi's device fingerprint saying "Smart TV" (``dev_cat`` 47); a TV can only be
        mapped to one of those (a PDU plug on the TV's switch, a speaker or a phone can't)."""
        data = self.request("GET", f"{LEGACY}/stat/sta")
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise UnifiError("unifi_schema")
        out = []
        for c in rows:
            mac = c.get("mac").strip().lower() if isinstance(c, dict) and isinstance(c.get("mac"), str) else ""
            if not MAC_RE.fullmatch(mac):
                continue
            out.append({"name": str(c.get("name") or c.get("hostname") or "")[:80], "mac": mac,
                        "ip": str(c.get("ip") or "")[:45],
                        "type": "WIRED" if c.get("is_wired") is True else "WIRELESS",
                        "uplink": str(c.get("last_uplink_name") or "")[:80],
                        "network_id": str(c.get("network_id") or "")[:64],
                        "tv": c.get("dev_cat") == TV_DEV_CAT})
        return out
