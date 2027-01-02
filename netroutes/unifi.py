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
import threading
import time

import urllib3
import urllib3.connection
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


class _Gate:
    """One request's send fence (round 3 item 3). The worker may write the request only while holding
    ``lock`` with ``cancelled`` unset, and marks ``sending`` as it starts; the caller giving up sets
    ``cancelled`` under the same lock. So a worker still connecting (TCP or TLS) when its request is
    abandoned never sends it, however late the handshake finishes, and ``sending`` says exactly whether
    the console may have got it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.sending = False
        self.conn = None

    def cancel(self):
        with self.lock:
            self.cancelled = True
            return self.sending


class _Cancelled(Exception):
    """Raised in an abandoned worker at the fence: nothing was written."""


_current = threading.local()  # the gate of the request this worker thread is running


class _GatedConnection(urllib3.connection.HTTPSConnection):
    """urllib3's HTTPS connection (pin checked in ``connect``), with the request behind the gate."""

    def connect(self):
        gate = getattr(_current, "gate", None)
        if gate is not None:
            gate.conn = self
        super().connect()

    def request(self, *args, **kwargs):
        gate = getattr(_current, "gate", None)
        if gate is not None:
            gate.conn = self
            with gate.lock:
                if gate.cancelled:
                    raise _Cancelled()
                gate.sending = True
        return super().request(*args, **kwargs)


def _shutdown(conn):
    """Shut down an abandoned worker's socket (mid-connect or mid-exchange) so it stops now."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _cut(resp):
    """Shut down the socket under an abandoned response so its worker's read ends now. A shutdown, not
    a close: closing the response would wait for the lock the worker's read holds."""
    sock = getattr(getattr(resp, "connection", None), "sock", None)
    if sock is None:
        raw = getattr(getattr(getattr(resp, "_fp", None), "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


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
        self._pool.ConnectionCls = _GatedConnection

    def _bound(self):
        """This request's wall-clock bound, connect to last body byte: what is left of the deadline, or
        connect + read without one. With too little left it isn't started (``unifi_timeout``, nothing
        sent)."""
        if self.deadline is None:
            return self._connect + self._read
        left = self.deadline - time.monotonic()
        if left < MIN_LEFT:
            raise UnifiError("unifi_timeout")
        return left

    def _timeout(self, bound):
        """urllib3's own per-phase bounds, each cut to ``bound`` (``total`` too). These alone don't bound a
        console that drips bytes (each socket read resets them), so :meth:`request` also stops waiting at
        ``bound`` whatever the socket is doing."""
        return urllib3.Timeout(connect=min(self._connect, bound), read=min(self._read, bound), total=bound)

    def close(self):
        self._pool.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def request(self, method, path, body=None):
        """The parsed JSON answer of one request. Raises :class:`UnifiError`.

        The exchange runs in a worker thread that is waited for at most the request's bound; one still
        running then is abandoned (its socket is closed under it) and the request is ``unifi_timeout``,
        ``maybe_sent`` for a write. So a request ends by the deadline even against a console that answers a
        byte at a time (code-review check 3)."""
        write = method not in ("GET", "HEAD")
        bound = self._bound()
        stop_at = time.monotonic() + bound
        headers = {"X-API-KEY": self._key, "Accept": "application/json", "Accept-Encoding": "identity"}
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        box = {}
        held = []
        gate = _Gate()

        def run():
            _current.gate = gate
            try:
                box["ok"] = self._exchange(method, path, data, headers, self._timeout(bound), write, held)
            except BaseException as exc:  # handed to the caller below
                box["err"] = exc
            finally:
                _current.gate = None

        worker = threading.Thread(target=run, name="unifi-request", daemon=True)
        worker.start()
        worker.join(max(0.0, stop_at - time.monotonic()))
        if worker.is_alive():
            # Abandon it: fence the send first (a worker still connecting never writes the request after
            # this), then cut its socket from here (a shutdown doesn't wait for the worker's read the way a
            # close can), and never wait for it. Its result is never used. Only a write the worker had
            # already started may have reached the console.
            sent = gate.cancel()
            _shutdown(gate.conn)
            for resp in held:
                _cut(resp)
            raise UnifiError("unifi_timeout", maybe_sent=write and sent)
        if "err" in box:
            raise box["err"]
        status, raw = box["ok"]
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

    def _exchange(self, method, path, data, headers, timeout, write, held):
        """One request and its body, in the worker thread: ``(status, raw)`` or :class:`UnifiError`.

        A transport failure is classified by the send fence, not by its exception type (round 4 item 3):
        a write may have landed exactly when its request had started going out (``gate.sending``). So a
        TLS or socket error before that (a handshake that times out or fails) is a refusal with nothing
        sent, and the same error after it (a broken TLS record in the reply to a PUT) is ``maybe_sent``."""
        gate = getattr(_current, "gate", None)

        def sent():
            if gate is None:  # not through request(): assume the worst for a write
                return write
            with gate.lock:
                return write and gate.sending

        try:
            resp = self._pool.urlopen(method, path, body=data, headers=headers, redirect=False, retries=False,
                                      preload_content=False, assert_same_host=True, timeout=timeout)
        except _Cancelled:
            raise UnifiError("unifi_timeout") from None  # abandoned before sending: never seen by anyone
        except SSLError as exc:
            if sent():
                raise UnifiError("unifi_lost", maybe_sent=True) from None
            # Before the request: the handshake (where the pin is checked) failed; nothing was sent.
            raise UnifiError("tls_pin_mismatch" if "ingerprint" in str(exc) else "unifi_tls") from None
        except (ConnectTimeoutError, NewConnectionError):
            raise UnifiError("unifi_unreachable", maybe_sent=sent()) from None
        except ReadTimeoutError:
            raise UnifiError("unifi_timeout", maybe_sent=sent()) from None
        except (ProtocolError, HTTPError, OSError):
            maybe = sent()
            raise UnifiError("unifi_lost" if maybe else "unifi_unreachable", maybe_sent=maybe) from None
        held.append(resp)
        try:
            raw = resp.read(MAX_BODY + 1, decode_content=False)
        except (ReadTimeoutError, ProtocolError, HTTPError, OSError, ValueError, AttributeError):
            raise UnifiError("unifi_timeout", maybe_sent=write) from None
        finally:
            resp.release_conn()
        return resp.status, raw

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
