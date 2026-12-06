"""Phone notifications: apps tell the admin something needs them, through ntfy.

Apps call ``bdh_sdk.notify.phone`` (the ``notify.phone`` broker op for
container apps, :class:`HubNotifyBackend` in-process). The hub POSTs the
message to ``<server>/<topic>`` on `ntfy <https://ntfy.sh>`_, titled
``"<hub>: <app>: <title>"``. The topic works like a password (anyone who
knows it can read and send), so it is a write-only secret in the vault and is
never logged or put in an error. Without a topic nothing is sent.

The same app's ``key`` goes out at most once every :data:`DEDUPE_SECONDS`
and each app at most :data:`RATE_LIMIT` an hour; this state is per process
and in memory. Sending happens on a short-lived thread so the caller never
waits on ntfy.
"""
import base64
import logging
import re
import threading
import time
from collections import deque
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)

VAULT_OWNER = "hub"
TOPIC_KEY = "ntfy_topic"
SERVER_KEY = "ntfy_server"
LINK_BASE_KEY = "notify_link_base"
DEFAULT_SERVER = "https://ntfy.sh"
DEDUPE_SECONDS = 6 * 3600
RATE_LIMIT = 20
RATE_WINDOW = 3600
TIMEOUT = 10
TAGS = "house"

TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SERVER_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/-]*)?$")
LINK_BASE_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+$")

_lock = threading.Lock()
_last_sent = {}  # (app_id, key) -> monotonic time it was sent
_recent = {}  # app_id -> deque of monotonic send times in the last RATE_WINDOW
_no_topic_logged = False


def _thread(fn, *args):
    threading.Thread(target=fn, args=args, name="ntfy", daemon=True).start()


# How a send runs; tests swap in a synchronous one.
runner = _thread


def reset():
    """Forget dedupe and rate-limit state (tests)."""
    global _no_topic_logged
    with _lock:
        _last_sent.clear()
        _recent.clear()
        _no_topic_logged = False


def server():
    from bdh_sdk.settings import app_setting

    return (app_setting("hub", SERVER_KEY, "") or "").strip().rstrip("/") or DEFAULT_SERVER


def link_base():
    """The hub's address for links in notifications (``https://hub.example``), or ``""``."""
    from bdh_sdk.settings import app_setting

    return (app_setting("hub", LINK_BASE_KEY, "") or "").strip().rstrip("/")


def topic_saved():
    from . import vault

    return TOPIC_KEY in vault.names(VAULT_OWNER)


def _topic():
    from . import vault

    try:
        return vault.get_secret(VAULT_OWNER, TOPIC_KEY)
    except (KeyError, vault.SecretStoreError):
        return None


def hub_name():
    from bdh_sdk.branding import brand

    return brand()["name"]


def _header(value):
    """``value`` as a header: one line, RFC 2047 encoded (which ntfy reads) unless plain ASCII."""
    value = " ".join(value.split())
    if value.isascii():
        return value
    return "=?UTF-8?B?" + base64.b64encode(value.encode()).decode() + "?="


def _request(topic, title, message, priority, click):
    url = f"{server()}/{quote(topic, safe='')}"
    headers = {"Title": _header(title), "Priority": priority, "Tags": TAGS,
               "Content-Type": "text/plain; charset=utf-8"}
    if click:
        headers["Click"] = click
    return url, headers, message.encode()


def _post(url, headers, body, who):
    """POST to ntfy. ``url`` holds the topic, so only ``who`` and the outcome are logged."""
    try:
        response = requests.post(url, data=body, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        log.warning("phone notification from %s not sent: %s", who, type(exc).__name__)
        return False
    if response.status_code >= 400:
        log.warning("phone notification from %s refused by ntfy: HTTP %s", who, response.status_code)
        return False
    return True


def _click(path):
    base = link_base()
    return f"{base}{path}" if base and path else None


def send(app_id, app_title, note, click_path=None):
    """Queue ``note`` (``bdh_sdk.notify.check``'s dict) from ``app_id``.

    ``click_path`` is the hub path the notification opens. Returns
    ``(delivered, reason)``: ``(True, None)`` when it was handed to the sender,
    else ``(False, "no_topic" | "duplicate" | "rate_limited")``.
    """
    global _no_topic_logged
    topic = _topic()
    if not topic:
        with _lock:
            first, _no_topic_logged = not _no_topic_logged, True
        if first:
            log.info("phone notifications are off: no ntfy topic in Settings → Phone notifications")
        return False, "no_topic"
    now = time.monotonic()
    key = note.get("key")
    with _lock:
        if key is not None:
            last = _last_sent.get((app_id, key))
            if last is not None and now - last < DEDUPE_SECONDS:
                log.debug("phone notification %s/%s skipped: sent recently", app_id, key)
                return False, "duplicate"
        sent = _recent.setdefault(app_id, deque())
        while sent and now - sent[0] >= RATE_WINDOW:
            sent.popleft()
        if len(sent) >= RATE_LIMIT:
            log.warning("phone notification from %s dropped: over %d an hour", app_id, RATE_LIMIT)
            return False, "rate_limited"
        sent.append(now)
        if key is not None:
            _last_sent[(app_id, key)] = now
    title = f"{hub_name()}: {app_title or _app_title(app_id)}: {note['title']}"
    url, headers, body = _request(topic, title, note["message"], note.get("priority") or "default",
                                  _click(click_path))
    runner(_post, url, headers, body, app_id)
    return True, None


def deliver(title, message, priority="default", click_path=None, who="appliances"):
    """POST one message to ntfy now, without dedupe or rate limits.

    For senders that keep their own schedule (the appliances outbox). Returns
    ``(ok, detail)``: ok only when ntfy answered 2xx; ``detail`` is
    ``"no_topic"``, ``"HTTP <code>"`` or the exception's name, never the topic.
    """
    ok, detail, _stage = deliver_staged(title, message, priority, click_path, who)
    return ok, detail


# How far a failed send got. Only the first three are certain the message
# never reached ntfy (nothing was sent); everything else may have been delivered.
BEFORE_SENDING = ("dns", "refused", "connect_timeout")


def _chain(exc):
    """``exc`` and every exception behind it (causes, contexts, urllib3's ``reason``, args)."""
    seen, todo = [], [exc]
    while todo and len(seen) < 32:
        e = todo.pop()
        if not isinstance(e, BaseException) or any(e is s for s in seen):
            continue
        seen.append(e)
        todo.extend([getattr(e, "reason", None), e.__cause__, e.__context__,
                     *[a for a in getattr(e, "args", ()) if isinstance(a, BaseException)]])
    return seen


def failure_stage(exc):
    """Where a failed POST stopped: ``"dns"``, ``"refused"`` or
    ``"connect_timeout"`` when it surely never sent anything, else
    ``"ambiguous"``. A sign that the request went out (a read timeout, the
    connection dropping or reset after sending) wins over anything else."""
    import socket

    chain = _chain(exc)
    names = {type(e).__name__ for e in chain}
    if any(isinstance(e, (requests.ReadTimeout, ConnectionResetError, BrokenPipeError)) for e in chain) or \
            names & {"ReadTimeoutError", "ProtocolError", "RemoteDisconnected", "IncompleteRead",
                     "ChunkedEncodingError", "SSLError"}:
        return "ambiguous"
    if any(isinstance(e, socket.gaierror) for e in chain) or "NameResolutionError" in names:
        return "dns"
    if any(isinstance(e, ConnectionRefusedError) for e in chain):
        return "refused"
    if any(isinstance(e, requests.ConnectTimeout) for e in chain) or "ConnectTimeoutError" in names:
        return "connect_timeout"
    return "ambiguous"


def deliver_staged(title, message, priority="default", click_path=None, who="appliances", timeout=TIMEOUT):
    """:func:`deliver`, also saying how far it got: ``(ok, detail, stage)``.

    ``stage`` is ``"sent"`` (2xx), ``"no_topic"``, ``"rejected"`` (a 4xx: ntfy
    answered and said no), one of :data:`BEFORE_SENDING`, or ``"ambiguous"``
    (a 3xx, never followed; a 5xx, a read timeout, the connection dropping after the request went
    out, anything else): a sender that must never send twice retries only
    :data:`BEFORE_SENDING`.
    """
    topic = _topic()
    if not topic:
        return False, "no_topic", "no_topic"
    url, headers, body = _request(topic, f"{hub_name()}: {title}", message, priority, _click(click_path))
    try:
        # No redirects: following a 307/308 would POST the message a second
        # time. A 3xx is "ambiguous" below (ntfy may have taken it).
        response = requests.post(url, data=body, headers=headers, timeout=timeout, allow_redirects=False)
    except Exception as exc:  # noqa: BLE001 - anything the transport raises is classified, never re-raised
        log.warning("phone notification from %s not sent: %s", who, type(exc).__name__)
        return False, type(exc).__name__, failure_stage(exc)
    if not 200 <= response.status_code < 300:
        log.warning("phone notification from %s refused by ntfy: HTTP %s", who, response.status_code)
        stage = "rejected" if 400 <= response.status_code < 500 else "ambiguous"
        return False, f"HTTP {response.status_code}", stage
    return True, f"HTTP {response.status_code}", "sent"


def send_test():
    """Send a test notification now, ignoring dedupe and limits: ``(ok, message)`` for the page."""
    topic = _topic()
    if not topic:
        return False, "Save a topic first."
    name = hub_name()
    url, headers, body = _request(topic, f"{name}: Test notification",
                                  f"Phone notifications from {name} work.", "default", _click("/"))
    if _post(url, headers, body, "the Settings test"):
        return True, "Sent. It should be on your phone in a few seconds."
    return False, "ntfy didn't take it; check the server and see the hub log."


def _app_title(app_id):
    """The app's name (``broker.names``); never blocks a notification on it."""
    try:
        from broker.names import name_for

        return name_for(app_id)
    except Exception:  # noqa: BLE001 - a title is cosmetic; never block a notification on it
        from broker.names import readable_id

        return readable_id(app_id)


class HubNotifyBackend:
    """``bdh_sdk.notify`` backend for in-process apps; their paths are already hub paths."""

    def phone(self, app_id, note):
        delivered, _reason = send(app_id, _app_title(app_id), note, note.get("click"))
        return delivered
