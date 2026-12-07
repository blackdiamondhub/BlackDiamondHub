"""Principal tickets (seam S5): who asked an app for a command, signed by the hub.

A **page ticket** is minted by the hub shell for one exact command (``POST /_bdh/tickets/page``, through
``embed-host.js``) and spent by ``appliances.command``. It is a command credential, not an identity: no
other op takes one.

- Format: ``bdhpt1.`` + Fernet, key HKDF-SHA256(``SECRET_KEY``, info ``bdh.principal-ticket.v1``).
- Payload: ``{tid, k: "page", app, inst, gen, sk, uid, cls, key, control, vd, rid}``; 30 s TTL.
- Opaque to apps, never logged, never stored: the hub keeps only SHA-256 of the ``tid``
  (:class:`~broker.models.TicketUse`, written in the accept transaction).

:func:`verify` checks what the ticket alone can say (crypto, expiry, install, generation, the exact
command); the principal (session, lease, user) is re-validated under row locks at accept
(``appliances.control.principals``). Every failure is the same :class:`BadTicket`, with no detail.

M8a (plan §2.1) adds three more kinds under the same key; ``k`` names the kind and each ``verify_*``
takes only its own:

- ``read`` (``POST /_bdh/tickets/read``): who is looking (install, generation, session, user, class,
  ``vid``); 120 s, used many times, never stored. Each use re-checks the principal (``principals.check``).
- ``action`` (``POST /_bdh/tickets/action``): one admin action (op, normalised-args digest, request id);
  30 s, single use (``TicketUse``).
- ``status``: minted in-process by the hub's tile-status pull for the role it pulls (no session); 60 s.

Every session ticket carries the visitor id ``vid`` (:func:`broker.visitor.vid`): a ticket presented with
another session's ``vid`` is refused, even for the same user and role.
"""
import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings

from bdh_sdk import appliance_contracts as contracts

PREFIX = "bdhpt1."
INFO = b"bdh.principal-ticket.v1"
TTL = 30
PAGE, READ, ACTION, STATUS = "page", "read", "action", "status"
TTLS = {PAGE: TTL, READ: 120, ACTION: 30, STATUS: 60}
CLASSES = ("admin", "guest")
MAX_LEN = 2048

_fernet = None
_fernet_secret = None


class BadTicket(Exception):
    """Any ticket failure: the caller answers ``bad_ticket`` with no detail."""


def derive(info, secret=None):
    """A Fernet key from ``SECRET_KEY`` for ``info`` (each use its own info: no key is shared)."""
    raw = (secret or settings.SECRET_KEY).encode()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(raw)
    return base64.urlsafe_b64encode(key)


def _f():
    global _fernet, _fernet_secret
    if _fernet is None or _fernet_secret != settings.SECRET_KEY:
        _fernet, _fernet_secret = Fernet(derive(INFO)), settings.SECRET_KEY
    return _fernet


def tid_hash(tid):
    return hashlib.sha256(tid.encode()).hexdigest()


@dataclass(frozen=True)
class Claim:
    """What a verified ticket says. ``uid`` is None for a guest."""

    tid: str
    app: str
    inst: int
    gen: int
    sk: str
    uid: int | None
    cls: str
    key: str
    control: str
    vd: str
    rid: str
    iat: int = 0  # when it was minted (epoch seconds): it stands until ``iat + TTL``
    vid: str = ""
    kind: str = PAGE
    op: str = ""
    ad: str = ""  # an action's normalised-args digest

    @property
    def tid_hash(self):
        return tid_hash(self.tid)

    @property
    def expires(self):
        return self.iat + TTLS.get(self.kind, TTL)


def _seal(body, now):
    body = {"tid": secrets.token_urlsafe(18), **body}
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    token = _f().encrypt_at_time(raw, int(now if now is not None else time.time()))
    return PREFIX + token.decode()


def _open(ticket, kind, now):
    """``(body, iat)`` of a well-formed, unexpired ticket of ``kind``; else :class:`BadTicket`."""
    if not isinstance(ticket, str) or not ticket.startswith(PREFIX) or len(ticket) > MAX_LEN:
        raise BadTicket()
    token = ticket[len(PREFIX):].encode()
    try:
        raw = _f().decrypt_at_time(token, TTLS[kind], int(now if now is not None else time.time()))
        iat = int(_f().extract_timestamp(token))
        body = json.loads(raw)
    except (InvalidToken, ValueError, TypeError):
        raise BadTicket() from None
    if not isinstance(body, dict) or body.get("k") != kind or not isinstance(body.get("tid"), str):
        raise BadTicket()
    return body, iat


def _claim(body, iat, kind):
    try:
        claim = Claim(tid=body["tid"], app=body["app"], inst=int(body["inst"]), gen=int(body["gen"]),
                      sk=body.get("sk") or "", uid=body.get("uid"), cls=body["cls"], key=body.get("key") or "",
                      control=body.get("control") or "", vd=body.get("vd") or "", rid=body.get("rid") or "",
                      iat=iat, vid=body.get("vid") or "", kind=kind, op=body.get("op") or "",
                      ad=body.get("ad") or "")
    except (ValueError, TypeError, KeyError):
        raise BadTicket() from None
    if claim.cls not in CLASSES or (claim.cls == "admin") != (isinstance(claim.uid, int)
                                                             and not isinstance(claim.uid, bool)):
        if kind != STATUS or claim.uid is not None:
            raise BadTicket()
    if kind != STATUS and (not isinstance(claim.sk, str) or not claim.sk):
        raise BadTicket()
    return claim


def _fence(claim, app_id, install_pk, generation):
    if (claim.app, claim.inst, claim.gen) != (app_id, int(install_pk), int(generation)):
        raise BadTicket()


def _vid_ok(claim, vid):
    """A session ticket is good only with the ``vid`` of the session it was minted for (H1)."""
    from django.utils.crypto import constant_time_compare

    if not claim.vid or not isinstance(vid, str) or not constant_time_compare(claim.vid, vid):
        raise BadTicket()


def mint_page(*, app_id, install_pk, generation, session_key, user_id, principal_class, key, control, value,
              request_id, vid="", now=None):
    """A page ticket for exactly this command. ``value`` is the normalised value (``check_command``)."""
    return _seal({"k": PAGE, "app": app_id, "inst": int(install_pk), "gen": int(generation), "sk": session_key,
                  "uid": user_id, "cls": principal_class, "key": key, "control": control,
                  "vd": contracts.value_digest(key, control, value), "rid": request_id, "vid": vid}, now)


def verify(ticket, *, app_id, install_pk, generation, key, control, value, request_id, vid=None, now=None):
    """The :class:`Claim` of a page ticket for this exact command by this install and token generation.
    ``value`` is the command's normalised value; ``vid``, when given, must be the ticket's. Raises
    :class:`BadTicket`."""
    body, iat = _open(ticket, PAGE, now)
    claim = _claim(body, iat, PAGE)
    try:
        digest = contracts.value_digest(key, control, value)
    except (TypeError, ValueError):
        raise BadTicket() from None
    expected = (app_id, int(install_pk), int(generation), key, control, digest, request_id)
    got = (claim.app, claim.inst, claim.gen, claim.key, claim.control, claim.vd, claim.rid)
    if expected != got:
        raise BadTicket()
    if vid is not None:
        _vid_ok(claim, vid)
    return claim


def mint_read(*, app_id, install_pk, generation, session_key, user_id, principal_class, vid, now=None):
    """A read ticket: who is looking at ``app_id``'s page, for 120 s."""
    return _seal({"k": READ, "app": app_id, "inst": int(install_pk), "gen": int(generation), "sk": session_key,
                  "uid": user_id, "cls": principal_class, "vid": vid}, now)


def verify_read(ticket, *, app_id, install_pk, generation, vid, now=None):
    """The :class:`Claim` of a read ticket for this install, generation and visitor. The principal itself is
    re-checked by the caller (``principals.check``) on every use."""
    body, iat = _open(ticket, READ, now)
    claim = _claim(body, iat, READ)
    _fence(claim, app_id, install_pk, generation)
    _vid_ok(claim, vid)
    return claim


def args_digest(op, args):
    """SHA-256 over the canonical JSON of an action's op and normalised args (plan §2.3.1, ``v:2``)."""
    raw = json.dumps({"v": 2, "op": op, "args": args}, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def mint_action(*, app_id, install_pk, generation, session_key, user_id, vid, op, args, request_id, now=None):
    """An action ticket: one admin action ``op`` with these normalised ``args``, once."""
    return _seal({"k": ACTION, "app": app_id, "inst": int(install_pk), "gen": int(generation), "sk": session_key,
                  "uid": user_id, "cls": "admin", "vid": vid, "op": op, "ad": args_digest(op, args),
                  "rid": request_id}, now)


def verify_action(ticket, *, app_id, install_pk, generation, vid, op, args, request_id, now=None):
    body, iat = _open(ticket, ACTION, now)
    claim = _claim(body, iat, ACTION)
    _fence(claim, app_id, install_pk, generation)
    _vid_ok(claim, vid)
    if claim.cls != "admin" or (claim.op, claim.ad, claim.rid) != (op, args_digest(op, args), request_id):
        raise BadTicket()
    return claim


def mint_status(*, app_id, install_pk, generation, principal_class, now=None):
    """A status ticket: the hub's tile-status pull for one role (plan §2.10). No session behind it."""
    return _seal({"k": STATUS, "app": app_id, "inst": int(install_pk), "gen": int(generation),
                  "cls": principal_class, "uid": None}, now)


def verify_status(ticket, *, app_id, install_pk, generation, now=None):
    body, iat = _open(ticket, STATUS, now)
    claim = _claim(body, iat, STATUS)
    _fence(claim, app_id, install_pk, generation)
    return claim
