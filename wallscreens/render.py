"""Render telemetry from the BDH Display kiosk: signed samples that say whether
the screen's picture is still being drawn.

The page's own heartbeat can't tell: page JS kept heartbeating while a graphics
fault froze the Mercer Island screen for over an hour (2026-12-06). So the
kiosk app reports natively, from its own thread, and signs every sample.

- **Key.** Agreed once by ECDH P-256 (``device/render-key/``, with the screen
  credential): the kiosk sends its public key, the hub replies with an
  ephemeral one, and each side derives the key with HKDF-SHA256 bound to the
  screen id and both public keys (:func:`derive`). The key itself never
  crosses the wire. The hub keeps it encrypted with the vault, first one only.
  An active man-in-the-middle during that first exchange is out of scope. The
  public exchange is kept, so a retry with the same kiosk public key (its reply
  was lost) gets the same hub public key; a different one gets 409.
- **Request.** ``Authorization: BDH-Render <public_id>:<hex>``, an HMAC-SHA256
  over the method, path, body hash, boot id, sequence and timestamp
  (:func:`request_mac`). No bearer token; a missing or bad signature is refused.
- **Replay.** Samples are accepted under a row lock on the screen's
  :class:`RenderState`: the sequence must rise within a boot, a new boot retires
  the old one for good, and (screen, boot, seq) is unique. The newest sample is
  the one the state points to.
- **Freshness.** Never from the device clock (it is only checked to be within
  30 s, as a replay window, and signed). Every signed reply carries a fresh
  ``hub_nonce``; the next sample echoes it, and is dated
  ``observed_at = nonce issued_at - age_ms`` (the kiosk measured before it sent,
  and sent after the hub issued the nonce, so this is never newer than the
  truth). A sample with no nonce, an unknown one, or whose ``observed_at`` was
  over 90 s old on arrival (so also any nonce over 90 s old) is kept but not
  ``eligible`` to count toward an action.

Nothing in the page heartbeat path reads or writes these rows.
"""
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import RenderKey, RenderSample, RenderState, WallScreen

log = logging.getLogger(__name__)

SCHEME = "BDH-Render"
VERSION = 1
MAX_BODY = 1024
KEY_BYTES = 32
POINT_BYTES = 65  # uncompressed P-256 public key
HKDF_SALT = b"BDH-Render-1"
HKDF_INFO = b"BDH-Render-1 key\n"
TS_SKEW_S = 30  # device clock vs hub, either way: a replay window only, never freshness
NONCE_KEEP = 4  # hub nonces remembered per screen
FRESH_S = 90  # a sample whose observed_at was older than this on arrival can't count toward an action
# observed_at = issued - age <= issued, so FRESH_S also caps the nonce's own age at 90 s (the ruling's
# 120 s limit, made stricter rather than kept as a second, never-binding check).
MAX_AGE_MS = 60_000
MAX_FAULT_LINES = 1000
KEEP = 40
RETIRED_KEEP = 20
KINDS = ("egl_swap", "sf_died", "gsl_proto", "gpu_thread_crash")

_VAULT_APP = "wallscreens"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SIG = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{1,32}")
_B64URL = re.compile(r"[A-Za-z0-9_-]+")
_NONCE = re.compile(r"[A-Za-z0-9_-]{22}")  # token_urlsafe(16)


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
    return type(v) is str and _UUID.fullmatch(v) is not None


def _kinds(v):
    # Types first: an unhashable element must fail the check, not raise.
    return (type(v) is list and all(type(k) is str and k in KINDS for k in v)
            and len(set(v)) == len(v))


def _nonce_or_null(v):
    return v is None or (type(v) is str and _NONCE.fullmatch(v) is not None)


SCHEMA = {
    "v": lambda v: type(v) is int and v == VERSION,
    "boot_id": _boot,
    "seq": _int(1, 2**62),
    "ts": _int(0, 2**40),
    "hub_nonce": _nonce_or_null,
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


def _point(value):
    """An uncompressed P-256 point (65 bytes) from unpadded base64url, checked to be on the curve."""
    from cryptography.hazmat.primitives.asymmetric import ec

    if type(value) is not str or len(value) > 100 or not _B64URL.fullmatch(value):
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        return None
    if len(raw) != POINT_BYTES or raw[0] != 4:
        return None
    try:
        return raw, ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError:
        return None


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def public_bytes(private):
    from cryptography.hazmat.primitives import serialization

    return private.public_key().public_bytes(serialization.Encoding.X962,
                                             serialization.PublicFormat.UncompressedPoint)


@sensitive_variables("private", "shared")
def derive(private, peer, screen_id, kiosk_pub, hub_pub):
    """The render key: HKDF-SHA256 over the ECDH secret, bound to the screen and both public keys.

    Either side calls it with its own private key and the other's public key; bdh-display's
    RenderKeyAgreement does the same and checks the same vectors.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    shared = private.exchange(ec.ECDH(), peer)
    info = HKDF_INFO + screen_id.encode() + b"\n" + kiosk_pub + hub_pub
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=HKDF_SALT, info=info).derive(shared)


@sensitive_variables("private", "key")
def agree_key(screen, value, private=None):
    """Agree the screen's key with the kiosk (first time only) and store it; returns the hub's
    public key (unpadded base64url) for the reply. ``value``: the kiosk's public key.

    Only public keys cross the wire. An active man-in-the-middle on the LAN during this first
    exchange is out of scope (trust on first use; plan section 1). The exchange is idempotent for
    the same kiosk public key: if the reply was lost, the retry gets the same hub public key (so
    the kiosk derives the same key); a different kiosk public key gets 409 ``key_set``.
    """
    from cryptography.hazmat.primitives.asymmetric import ec

    from hub_settings import vault

    kiosk = _point(value)
    if kiosk is None:
        raise Refused(400, "bad_key", screen)
    kiosk_b64 = _b64(kiosk[0])  # canonical form

    def again():
        row = RenderKey.objects.filter(screen=screen).first()
        if row is None:
            return None
        if row.kiosk_pub and hmac.compare_digest(row.kiosk_pub, kiosk_b64):
            return row.hub_pub
        raise Refused(409, "key_set", screen)

    stored = again()
    if stored is not None:
        return stored
    private = private or ec.generate_private_key(ec.SECP256R1())
    hub_pub = public_bytes(private)
    key = derive(private, kiosk[1], screen.public_id, kiosk[0], hub_pub)
    try:
        kid, nonce, ciphertext = vault.encrypt(_VAULT_APP, _vault_name(screen), key.hex())
    except vault.SecretStoreError:
        raise Refused(503, "no_vault", screen) from None
    try:
        with transaction.atomic():
            RenderKey.objects.create(screen=screen, key_id=kid, nonce=nonce, ciphertext=ciphertext,
                                     kiosk_pub=kiosk_b64, hub_pub=_b64(hub_pub))
            RenderState.objects.get_or_create(screen=screen)
    except IntegrityError:
        # A concurrent agreement won: same kiosk key gets its answer, another gets 409.
        stored = again()
        if stored is None:
            raise Refused(409, "key_set", screen) from None
        return stored
    return _b64(hub_pub)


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
    public_id, _, sig = value.partition(":")
    if scheme != SCHEME or not _ID.fullmatch(public_id) or not _SIG.fullmatch(sig):
        return None, None
    return public_id, sig


@sensitive_variables("key")
def accept(request, now=None):
    """Check and store one sample. Returns ``(screen, sample, key, hub_nonce)``, where
    ``hub_nonce`` is the fresh nonce for the signed reply; raises :class:`Refused`."""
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
    if abs((now or timezone.now()).timestamp() - data["ts"]) > TS_SKEW_S:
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
            # Receipt time is taken under the lock, so it never runs backwards against the state.
            received = now or timezone.now()
            issued = _issued(state, data["hub_nonce"])
            age = timedelta(milliseconds=data["age_ms"])
            if issued is None:
                observed, eligible = received - age, False
            else:
                observed = issued - age
                eligible = (received - observed).total_seconds() <= FRESH_S
            hub_nonce = secrets.token_urlsafe(16)
            # Dated at receipt (before the reply goes out), so observed_at from it stays conservative.
            state.nonces = (list(state.nonces) + [[hub_nonce, received.isoformat()]])[-NONCE_KEEP:]
            state.save()
            sample = RenderSample.objects.create(
                screen=screen, boot_id=boot, seq=seq, received_at=received,
                observed_at=observed, eligible=eligible, data=data)
            old = list(RenderSample.objects.filter(screen=screen).order_by("-pk")
                       .values_list("pk", flat=True)[KEEP:])
            if old:
                RenderSample.objects.filter(pk__in=old).delete()
    except IntegrityError:
        raise Refused(409, "replay", screen) from None
    return screen, sample, key, hub_nonce


def _issued(state, nonce):
    """When the hub issued ``nonce`` to this screen, or None if it isn't one of the last few."""
    if nonce is None:
        return None
    for value, at in state.nonces:
        if hmac.compare_digest(value, nonce):
            return datetime.fromisoformat(at)
    return None


def note_refused(refused, now=None):
    """Count a refusal on its screen (when known). Never logs the request."""
    if refused.screen is None:
        return
    WallScreen.objects.filter(pk=refused.screen.pk).update(
        render_rejects=F("render_rejects") + 1, render_reject_reason=refused.reason[:20],
        render_reject_at=now or timezone.now())
    log.warning("render sample from %s refused: %s", refused.screen.public_id, refused.reason)


def latest(screen_ids=None):
    """``{screen pk: newest RenderSample}``: the sample each screen's :class:`RenderState` points to
    (its current boot and last accepted seq), never ranked by time."""
    states = RenderState.objects.exclude(boot_id="")
    if screen_ids is not None:
        states = states.filter(screen_id__in=screen_ids)
    want = {(sid, boot, seq) for sid, boot, seq in states.values_list("screen_id", "boot_id", "last_seq")}
    if not want:
        return {}
    match = Q()
    for sid, boot, seq in want:
        match |= Q(screen_id=sid, boot_id=boot, seq=seq)
    return {row.screen_id: row for row in RenderSample.objects.filter(match)}
