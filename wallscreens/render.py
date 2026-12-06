"""Render telemetry from the BDH Display kiosk: signed samples that say whether
the screen's picture is still being drawn.

The page's own heartbeat can't tell: page JS kept heartbeating while a graphics
fault froze the Mercer Island screen for over an hour (2026-12-06). So the
kiosk app reports natively, from its own thread, and signs every sample.

- **Key.** The kiosk makes a 32-byte key and sends it once, with its screen
  credential (``device/render-key/``). The hub keeps it encrypted with the
  vault and takes the first key only. After that the key never crosses the wire.
- **Request.** ``Authorization: BDH-Render <public_id>:<hex>``, an HMAC-SHA256
  over the method, path, body hash, boot id, sequence and timestamp
  (:func:`request_mac`). No bearer token; a missing or bad signature is refused.
- **Replay.** Samples are accepted under a row lock on the screen's
  :class:`RenderState`: the sequence must rise within a boot, a new boot retires
  the old one for good, and (screen, boot, seq) is unique.
- **Freshness.** ``observed_at`` is the hub's receipt time less the kiosk's own
  monotonic ``age_ms`` (time from measuring to sending).

Nothing in the page heartbeat path reads or writes these rows.
"""
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import RenderKey, RenderSample, RenderState, WallScreen

log = logging.getLogger(__name__)

SCHEME = "BDH-Render"
VERSION = 1
MAX_BODY = 1024
KEY_BYTES = 32
TS_SKEW_S = 120
MAX_AGE_MS = 60_000
MAX_FAULT_LINES = 1000
KEEP = 40
RETIRED_KEEP = 20
KINDS = ("egl_swap", "sf_died", "gsl_proto", "gpu_thread_crash")

_VAULT_APP = "wallscreens"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SIG = re.compile(r"^[0-9a-f]{64}$")
_ID = re.compile(r"^[0-9a-f]{1,32}$")


class Refused(Exception):
    """A sample the hub won't take: ``status`` for the reply, ``reason`` for the screen's record."""

    def __init__(self, status, reason, screen=None):
        super().__init__(reason)
        self.status, self.reason, self.screen = status, reason, screen


# ---- schema v1 ----------------------------------------------------------------------------

def _int(lo=None, hi=None):
    def check(v):
        return type(v) is int and (lo is None or v >= lo) and (hi is None or v <= hi)
    return check


def _int_or_null(v):
    return v is None or (type(v) is int and v >= 0)


def _bool(v):
    return type(v) is bool


def _bool_or_null(v):
    return v is None or type(v) is bool


def _boot(v):
    return type(v) is str and bool(_UUID.match(v))


def _kinds(v):
    return type(v) is list and len(set(v)) == len(v) and all(type(k) is str and k in KINDS for k in v)


SCHEMA = {
    "v": lambda v: type(v) is int and v == VERSION,
    "boot_id": _boot,
    "seq": _int(1, 2**62),
    "ts": _int(0, 2**40),
    "age_ms": _int(0, MAX_AGE_MS),
    "uptime_s": _int(0, 2**40),
    "screen_on": _bool_or_null,
    "visible": _bool_or_null,
    "frame_age_s": _int_or_null,
    "main_stall_s": _int_or_null,
    "fault_lines": _int(0, MAX_FAULT_LINES),
    "fault_kinds": _kinds,
    "fault_inherited": _bool,
    "log_ok": _bool,
    "log_lines": _int(0, 2**31),
    "stall_kills": _int(0, 2**31),
}


def valid(data):
    """Whether ``data`` is exactly a v1 sample: every key, no others, each of its type."""
    return (isinstance(data, dict) and set(data) == set(SCHEMA)
            and all(check(data[k]) for k, check in SCHEMA.items()))


# ---- signatures ---------------------------------------------------------------------------

def _sha(body):
    return hashlib.sha256(body).hexdigest()


@sensitive_variables("key")
def request_mac(key, method, path, body, boot_id, seq, ts):
    msg = f"{SCHEME}-1\n{method}\n{path}\n{_sha(body)}\n{boot_id}\n{seq}\n{ts}"
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


@sensitive_variables("key")
def response_mac(key, boot_id, seq, body):
    msg = f"{SCHEME}-1-resp\n{boot_id}\n{seq}\n{_sha(body)}"
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


# ---- the key ------------------------------------------------------------------------------

def _vault_name(screen):
    return f"render:{screen.public_id}"


@sensitive_variables("raw", "key", "value")
def set_key(screen, value):
    """Store the kiosk's key, first one only. ``value``: unpadded base64url of 32 bytes."""
    from hub_settings import vault

    if type(value) is not str or len(value) > 64:
        raise Refused(400, "bad_key", screen)
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        raise Refused(400, "bad_key", screen) from None
    if len(raw) != KEY_BYTES:
        raise Refused(400, "bad_key", screen)
    try:
        kid, nonce, ciphertext = vault.encrypt(_VAULT_APP, _vault_name(screen), raw.hex())
    except vault.SecretStoreError:
        raise Refused(503, "no_vault", screen) from None
    try:
        with transaction.atomic():
            RenderKey.objects.create(screen=screen, key_id=kid, nonce=nonce, ciphertext=ciphertext)
            RenderState.objects.get_or_create(screen=screen)
    except IntegrityError:
        raise Refused(409, "key_set", screen) from None


@sensitive_variables("row")
def _key(screen):
    from hub_settings import vault

    row = RenderKey.objects.filter(screen=screen).first()
    if row is None:
        return None
    try:
        return bytes.fromhex(vault.decrypt(_VAULT_APP, _vault_name(screen), row.key_id, row.nonce, row.ciphertext))
    except vault.SecretStoreError:
        raise Refused(503, "no_vault", screen) from None


# ---- accepting a sample -------------------------------------------------------------------

def _auth(header):
    scheme, _, value = (header or "").partition(" ")
    public_id, _, sig = value.strip().partition(":")
    if scheme != SCHEME or not _ID.match(public_id) or not _SIG.match(sig):
        return None, None
    return public_id, sig


@sensitive_variables("key")
def accept(request, now=None):
    """Check and store one sample. Returns ``(screen, sample, key)``; raises :class:`Refused`."""
    body = request.body or b""
    if len(body) > MAX_BODY:
        raise Refused(413, "too_big")
    public_id, sig = _auth(request.META.get("HTTP_AUTHORIZATION"))
    if public_id is None:
        raise Refused(401, "no_auth")
    screen = WallScreen.objects.filter(public_id=public_id).first()
    if screen is None:
        raise Refused(401, "no_auth")
    key = _key(screen)
    if key is None:
        raise Refused(401, "no_key", screen)
    try:
        data = json.loads(body)
    except ValueError:
        raise Refused(400, "schema", screen) from None
    if not (isinstance(data, dict) and _boot(data.get("boot_id")) and SCHEMA["seq"](data.get("seq"))
            and SCHEMA["ts"](data.get("ts"))):
        raise Refused(400, "schema", screen)
    want = request_mac(key, request.method, request.path, body, data["boot_id"], data["seq"], data["ts"])
    if not hmac.compare_digest(want, sig):
        raise Refused(401, "bad_sig", screen)
    if not valid(data):
        raise Refused(400, "schema", screen)
    now = now or timezone.now()
    if abs(now.timestamp() - data["ts"]) > TS_SKEW_S:
        raise Refused(409, "clock", screen)
    try:
        with transaction.atomic():
            state, _ = RenderState.objects.get_or_create(screen=screen)
            state = RenderState.objects.select_for_update().get(pk=state.pk)
            boot, seq = data["boot_id"], data["seq"]
            if boot in state.retired:
                raise Refused(409, "retired_boot", screen)
            if boot == state.boot_id:
                if seq <= state.last_seq:
                    raise Refused(409, "replay", screen)
            else:
                if state.boot_id:
                    state.retired = (list(state.retired) + [state.boot_id])[-RETIRED_KEEP:]
                state.boot_id = boot
            state.last_seq = seq
            state.save()
            sample = RenderSample.objects.create(
                screen=screen, boot_id=boot, seq=seq, received_at=now,
                observed_at=now - timedelta(milliseconds=data["age_ms"]), data=data)
            old = list(RenderSample.objects.filter(screen=screen).order_by("-received_at", "-pk")
                       .values_list("pk", flat=True)[KEEP:])
            if old:
                RenderSample.objects.filter(pk__in=old).delete()
    except IntegrityError:
        raise Refused(409, "replay", screen) from None
    return screen, sample, key


def note_refused(refused, now=None):
    """Count a refusal on its screen (when known). Never logs the request."""
    if refused.screen is None:
        return
    WallScreen.objects.filter(pk=refused.screen.pk).update(
        render_rejects=F("render_rejects") + 1, render_reject_reason=refused.reason[:20],
        render_reject_at=now or timezone.now())
    log.warning("render sample from %s refused: %s", refused.screen.public_id, refused.reason)


def latest(screen_ids=None):
    """``{screen pk: newest RenderSample}`` for every screen that has one."""
    rows = RenderSample.objects.order_by("screen_id", "-received_at", "-pk")
    if screen_ids is not None:
        rows = rows.filter(screen_id__in=screen_ids)
    out = {}
    for row in rows:  # at most KEEP rows per screen
        out.setdefault(row.screen_id, row)
    return out
