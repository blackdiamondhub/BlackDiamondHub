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
PAGE = "page"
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

    @property
    def tid_hash(self):
        return tid_hash(self.tid)

    @property
    def expires(self):
        return self.iat + TTL


def mint_page(*, app_id, install_pk, generation, session_key, user_id, principal_class, key, control, value,
              request_id, now=None):
    """A page ticket for exactly this command. ``value`` is the normalised value (``check_command``)."""
    body = {"tid": secrets.token_urlsafe(18), "k": PAGE, "app": app_id, "inst": int(install_pk),
            "gen": int(generation), "sk": session_key, "uid": user_id, "cls": principal_class, "key": key,
            "control": control, "vd": contracts.value_digest(key, control, value), "rid": request_id}
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    token = _f().encrypt_at_time(raw, int(now if now is not None else time.time()))
    return PREFIX + token.decode()


def verify(ticket, *, app_id, install_pk, generation, key, control, value, request_id, now=None):
    """The :class:`Claim` of a page ticket for this exact command by this install and token generation.
    ``value`` is the command's normalised value. Raises :class:`BadTicket`."""
    if not isinstance(ticket, str) or not ticket.startswith(PREFIX) or len(ticket) > MAX_LEN:
        raise BadTicket()
    try:
        raw = _f().decrypt_at_time(ticket[len(PREFIX):].encode(), TTL,
                                   int(now if now is not None else time.time()))
        iat = _f().extract_timestamp(ticket[len(PREFIX):].encode())
        body = json.loads(raw)
        claim = Claim(tid=body["tid"], app=body["app"], inst=int(body["inst"]), gen=int(body["gen"]),
                      sk=body["sk"], uid=body["uid"], cls=body["cls"], key=body["key"], control=body["control"],
                      vd=body["vd"], rid=body["rid"], iat=int(iat))
    except (InvalidToken, ValueError, TypeError, KeyError):
        raise BadTicket() from None
    if body.get("k") != PAGE or not isinstance(claim.tid, str) or not isinstance(claim.sk, str) or not claim.sk:
        raise BadTicket()
    if claim.cls not in ("admin", "guest") or (claim.cls == "admin") != isinstance(claim.uid, int):
        raise BadTicket()
    try:
        digest = contracts.value_digest(key, control, value)
    except (TypeError, ValueError):
        raise BadTicket() from None
    expected = (app_id, int(install_pk), int(generation), key, control, digest, request_id)
    got = (claim.app, claim.inst, claim.gen, claim.key, claim.control, claim.vd, claim.rid)
    if expected != got:
        raise BadTicket()
    return claim
