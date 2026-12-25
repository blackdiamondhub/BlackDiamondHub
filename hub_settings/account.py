"""A connector's cloud sign-in on its Settings page (#592, plan §1.4, §1.7, §1.8).

The hub owns the credential revision (``cred_rev``), the single-use challenges behind every button on
the account card, and the tap that sends one of them to the app's ``account_accept`` hook. Nothing here
logs, stores or audits a one-time code.
"""
import hashlib
import ipaddress
import json
import logging
import math
import os
import time
from datetime import timedelta
from urllib.parse import urlsplit

from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

log = logging.getLogger(__name__)

#: A rendered account-card button can be tapped for this long (plan §1.7.1).
CHALLENGE_TTL = timedelta(minutes=10)
#: A challenge's row outlives its expiry by this much, so the same challenge seen again stays used.
SWEEP_AFTER = timedelta(days=1)
#: Per action: (signed deadline, read timeout) in seconds (plan §1.8.2). Send code may run a password
#: sign-in, the chooser and two sends; still inside the runtime's 30 s nonce window.
TAP_TIMING = {"accept": (12, 15), "mfa_verify": (12, 15), "mfa_send": (25, 30)}
#: Reading the card's state.
READ_TIMEOUT = 8
#: Which challenge purpose and stage each action may consume (plan §1.8.2).
FITS = {"accept": {("terms", ""), ("consent", "")}, "mfa_send": {("mfa", "send"), ("mfa", "code")},
        "mfa_verify": {("mfa", "code")}}
#: Headers a request that came through the public tunnel (Cloudflare) or any proxy carries.
PROXY_HEADERS = ("HTTP_CF_CONNECTING_IP", "HTTP_CF_RAY", "HTTP_CF_VISITOR", "HTTP_X_FORWARDED_FOR",
                 "HTTP_FORWARDED")
_LAN_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))


def account_keys(install):
    """The setting keys ``install``'s ``cred_rev`` covers: ``()`` unless its manifest declares the
    ``account`` hook with a valid ``account_settings`` list."""
    from broker.remote import _account_settings

    manifest = getattr(install, "manifest", None)
    if not isinstance(manifest, dict) or "account" not in (manifest.get("hooks") or ()):
        return ()
    return _account_settings(manifest)


def cred_rev(app_id, keys):
    """SHA-256 over ``keys`` in order: a secret's ``(name, key_id, nonce)`` (every save writes a fresh
    nonce, so every save is a new revision), a plain setting's ``(key, value, updated_at)``, else
    ``default``. ``""`` for an app with no account keys. Values never leave this function."""
    from .models import AppSecret, AppSetting

    if not keys:
        return ""
    secrets = {r.name: r for r in AppSecret.objects.filter(app_id=app_id, name__in=keys)}
    plain = {r.key: r for r in AppSetting.objects.filter(app_id=app_id, key__in=keys)}
    parts = []
    for key in keys:
        if key in secrets:
            row = secrets[key]
            parts.append([key, "secret", row.key_id, bytes(row.nonce).hex()])
        elif key in plain:
            row = plain[key]
            parts.append([key, "setting", json.dumps(row.value, sort_keys=True), row.updated_at.isoformat()])
        else:
            parts.append([key, "default"])
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def install_cred_rev(install):
    return cred_rev(install.app_id, account_keys(install))


def account_admin(request):
    """Who may see the account card's controls and tap them: an active staff user, not on a wall screen
    (its session carries ``wallscreens.core.SESSION_DEVICE``), plan §1.7.1."""
    from hub.guest_access import is_admin
    from wallscreens.core import SESSION_DEVICE

    session = getattr(request, "session", None)
    return is_admin(getattr(request, "user", None)) and not (session is not None and session.get(SESSION_DEVICE))


def _lan_ip(text):
    try:
        ip = ipaddress.ip_address((text or "").strip("[]"))
    except ValueError:
        return False
    return any(ip in net for net in _LAN_NETS if net.version == ip.version)


def _public_host():
    """The hub's public name: HOST's host when HOST is https (the tunnel), else ""."""
    u = urlsplit((os.getenv("HOST") or "").split(",")[0].strip())
    return (u.hostname or "") if u.scheme == "https" else ""


def lan_origin(request):
    """Whether ``request`` came from the site's home network (plan §1.8.8): a private (RFC 1918 / ULA)
    peer, a LAN name for the hub (a private IP, or an ALLOWED_HOSTS name that isn't the public one) and
    no proxy or tunnel header. A code is entered only from here."""
    from django.conf import settings

    meta = request.META
    if not _lan_ip(meta.get("REMOTE_ADDR", "")) or any(meta.get(h) for h in PROXY_HEADERS):
        return False
    host = urlsplit("//" + request.get_host()).hostname or ""
    if _lan_ip(host):
        return True
    names = {h.lower() for h in settings.ALLOWED_HOSTS if h and h != "*" and not h.startswith(".")}
    return host.lower() in names and host.lower() != _public_host().lower()


def lan_url(app_id):
    """``(url, address)`` of ``app_id``'s settings page on the home network, or ``("", "")``: the base is
    ``HUB_LAN_URL``, else HOST when it is http on a private IP (plan §1.8.4). Shown only on that page."""
    base = (os.getenv("HUB_LAN_URL") or "").strip().rstrip("/")
    if not base:
        u = urlsplit((os.getenv("HOST") or "").split(",")[0].strip())
        if u.scheme == "http" and _lan_ip(u.hostname or ""):
            base = f"http://{u.netloc}"
    if not base:
        return "", ""
    url = f"{base}/settings/app/{app_id}/"
    return url, url.split("://", 1)[-1]


def _hash(challenge):
    return hashlib.sha256(challenge.encode()).hexdigest()


def _session_hash(request):
    from broker.visitor import vid

    session = getattr(request, "session", None)
    return vid(getattr(session, "session_key", "") or "")


def read_state(request, install):
    """The app's ``account`` hook for this admin: ``(AccountState or None, cred_rev)``. None when the app
    can't be asked (stopped, held, not answering, a bad answer) and, before anything is sent, for anyone who
    isn't :func:`account_admin` (a leased wall screen is never asked for account data). A challenge in the
    answer is stored (its hash) for this user and session the first time it is seen, so the button it backs
    can be tapped once within :data:`CHALLENGE_TTL`; a later redraw never changes that row. Rows are swept
    a day after they expire."""
    import requests
    from bdh_sdk import appliances as ap

    from appliances import bindings
    from broker import remote, visitor

    from .models import AccountChallenge

    AccountChallenge.objects.filter(expires_at__lte=timezone.now() - SWEEP_AFTER).delete()
    rev = install_cred_rev(install) if install is not None else ""
    if install is None or not install.enabled or not account_admin(request):
        return None, rev
    image = bindings.admitted_now(install)
    if image is None:
        return None, rev
    try:
        resp = remote.signed_request(install, "POST", "/_bdh/hook", {"hook": "account", "cred_rev": rev},
                                     timeout=READ_TIMEOUT, identity=visitor.for_request(request), wake=False,
                                     image=image or None)
        if resp.status_code != 200:
            return None, rev
        state = ap.AccountState.from_dict(resp.json()["result"])
    except (remote.RemoteError, requests.RequestException, ValueError, KeyError, TypeError) as exc:
        log.info("%s: account not read: %s", install.app_id, type(exc).__name__)
        return None, rev
    if state.challenge:
        # First sight only: the binding (user, session), expiry and consumption never change on a redraw.
        AccountChallenge.objects.get_or_create(challenge_hash=_hash(state.challenge), defaults=dict(
            app_id=install.app_id, install_pk=install.pk, image_digest=image or "", purpose=state.purpose,
            stage=state.mfa_stage if state.purpose == "mfa" else "", user_id=request.user.pk,
            session_hash=_session_hash(request), cred_rev=rev, expires_at=timezone.now() + CHALLENGE_TTL))
    return state, rev


def challenge_usable(request, install, state):
    """Whether this request can still tap ``state``'s challenge (review R1): its row is unconsumed, unexpired
    and bound to this user and session. A redraw never re-arms a row, so a card whose challenge fails this
    offers Refresh (a new ``account`` read, which brings a new challenge) instead of a tap that would be
    ``stale``."""
    if state is None or not state.challenge or install is None:
        return True
    return challenge_expires(request, install, state) is not None


def challenge_expires(request, install, state):
    """When this request's row for ``state``'s challenge stops being tappable (epoch seconds), or None when
    there's no such usable row."""
    from .models import AccountChallenge

    if state is None or not state.challenge or install is None:
        return None
    row = AccountChallenge.objects.filter(
        challenge_hash=_hash(state.challenge), app_id=install.app_id, install_pk=install.pk,
        user_id=request.user.pk, session_hash=_session_hash(request), consumed_at__isnull=True,
        expires_at__gt=timezone.now()).only("expires_at").first()
    return row.expires_at.timestamp() if row else None


def machines(state, rev):
    """The serials the account lists now, or None when unknown: no state, a state other than ``ok``, or a
    list for another credential revision (plan §0.5.10 item 2). ``()`` is a real, empty list."""
    if state is None or state.state != "ok" or not rev or state.machines_cred_rev != rev:
        return None
    return tuple(state.machines or ())


def listen_check(request, install, local_id):
    """The ``account_check`` a bind of ``local_id`` to an account connector needs (#592, review A3), read
    outside every lock, or None when the account doesn't list machines now (the bind is then refused)."""
    state, rev = read_state(request, install)
    serials = machines(state, rev)
    return None if serials is None else (local_id, serials, rev)


@sensitive_variables()
def tap(request, install, challenge, action, code=None):
    """One account-card tap (plan §1.7.1, §1.8.2): ``{"outcome": ..., ["retry_at": ...]}``.

    Off the home network a code action is ``not_lan`` and a malformed code ``bad_format``, both before the
    challenge is touched. The challenge must fit the action, else ``stale`` (kept). It is consumed with one
    ``UPDATE`` of ``consumed_at`` (the row stays, so no redraw re-arms it) matching every field, in the
    transaction that writes the attempt's audit entry. Then, under
    the install row lock, the install must still be enabled and run the image and credential revision the
    challenge was rendered for, and one signed, image-pinned ``account_accept`` goes out with a deadline.
    No retry. The code goes into that body only."""
    import requests
    from bdh_sdk import appliances as ap
    from django.db import transaction

    from appliances import bindings
    from broker import remote, visitor
    from broker.models import AppInstall, AuditEntry

    from .models import AccountChallenge

    if action not in TAP_TIMING or not isinstance(challenge, str) or not challenge:
        return {"outcome": "stale"}
    if action in ("mfa_send", "mfa_verify") and not lan_origin(request):
        return {"outcome": "not_lan"}
    if action == "mfa_verify":
        try:
            code = ap.normalize_code(code or "")
        except ValueError:
            return {"outcome": "bad_format"}
    else:
        code = None
    match = dict(challenge_hash=_hash(challenge), app_id=install.app_id, install_pk=install.pk,
                 user_id=request.user.pk, session_hash=_session_hash(request))
    row = AccountChallenge.objects.filter(expires_at__gt=timezone.now(), **match).first()
    if row is None or (row.purpose, row.stage) not in FITS[action]:
        return {"outcome": "stale"}
    who = {"uid": request.user.pk, "username": request.user.get_username(), "install": install.pk,
           "image": row.image_digest, "purpose": row.purpose}
    with transaction.atomic():
        if not AccountChallenge.objects.filter(pk=row.pk, expires_at__gt=timezone.now(), consumed_at__isnull=True,
                                               purpose=row.purpose, stage=row.stage, cred_rev=row.cred_rev,
                                               **match).update(consumed_at=timezone.now()):
            return {"outcome": "stale"}
        AuditEntry.record(install.app_id, f"account.{action}.attempt", True, json.dumps(who, sort_keys=True))
    deadline_s, timeout = TAP_TIMING[action]
    result = {"outcome": "stale"}
    with transaction.atomic():
        locked = AppInstall.objects.select_for_update().filter(pk=install.pk, app_id=install.app_id).first()
        digest = row.image_digest
        if (locked is not None and locked.enabled and bindings.admitted_now(locked) == digest
                and install_cred_rev(locked) == row.cred_rev):
            body = {"hook": "account_accept", "challenge": challenge, "cred_rev": row.cred_rev, "action": action,
                    "deadline": int((time.time() + deadline_s) * 1000)}
            if code is not None:
                body["code"] = code
            try:
                resp = remote.signed_request(locked, "POST", "/_bdh/hook", body, timeout=timeout,
                                             identity=visitor.for_request(request), wake=False, image=digest or None,
                                             guard=lambda: bindings.admitted_now(locked) == digest)
                if resp.status_code == 200:
                    result = ap.AccountResult.from_dict(resp.json()["result"]).to_dict()
                else:
                    log.warning("account.%s answered %s", action, resp.status_code)
                    result = {"outcome": "error" if resp.status_code in REFUSED_UNREAD else "no_answer"}
            except (remote.RemoteError, requests.RequestException, ValueError, KeyError, TypeError) as exc:
                log.warning("account.%s dispatch failed: %s", action, type(exc).__name__)
                result = {"outcome": "error" if _not_sent(exc) else "no_answer"}
            del body
    code = None
    AuditEntry.record(install.app_id, f"account.{action}.outcome", result["outcome"] not in ("error", "stale"),
                      json.dumps({**who, "outcome": result["outcome"]}, sort_keys=True))
    return result


#: Statuses the app's runtime answers before it calls the app's hook (bad signature, body or identity):
#: the hook never ran, so nothing went to the vendor.
REFUSED_UNREAD = frozenset({400, 401, 403, 404, 405, 413, 415})


def _not_sent(exc):
    """Whether a failed ``account_accept`` dispatch certainly sent nothing (review A5): the hub or the
    supervisor refused before the app got it (no supervisor, another build, the app stopped, the connection
    never made). Anything else (a timeout, a cut connection, an answer from the wrong build, a bad answer)
    may have reached the app: ``no_answer``, never retried."""
    import requests

    from broker import remote

    if isinstance(exc, remote.RemoteError):
        return not getattr(exc, "sent", False)
    if isinstance(exc, remote._NotRunning):
        return True
    return isinstance(exc, requests.ConnectionError) and getattr(exc, "connected", None) is False


# -- the account card (ux.md v5.3 §3) ----------------------------------------------------------------------

READY = ("Tap Send code and GE emails a 6\u2011digit code to the account's address. It usually arrives in about "
         "30 seconds.")
SENT = ("GE emailed a 6\u2011digit code to the account's address. It usually arrives in about 30 seconds; check spam "
        "too.")
#: Notes for a tap's own outcome, over the state the card shows after it.
OUTCOME_NOTES = {
    "stale": ("info", "This changed in the meantime. Here's where it is now."),
    "rejected": ("bad", "GE didn't take that. Try again in a minute."),
    "bad_format": ("info", "Enter only the 6 digits from the email."),
    "send_failed": ("bad", "Code not sent: GE didn't answer. Try again in a minute."),
}
#: ``no_answer`` (the tap may have reached GE, review A5/R2) per tapped action; never "not sent". The Send
#: code line is a placeholder: a code from that send can still be used (plan §1.8.1 step 7), so ux.md v5.5's
#: "it won't work here" line isn't shipped.
NO_ANSWER_NOTES = {
    "mfa_send": ("bad", "GE didn't answer, so the hub can't tell if a code was sent."),
    "mfa_verify": ("bad", "Not signed in yet: GE didn't answer. Wait a minute, then tap Sign in again with the "
                          "same code."),
    "accept": ("bad", "GE didn't answer, so the hub can't tell if that went through. Reload this page in a "
                      "minute; if this card is still here, tap {button} again."),
}
#: Signed in, but GE's newest sign-in isn't saved yet (lead ruling b, ux.md v5.10): alerts keep running on the
#: sign-in in memory. ``save_pending`` while the hub is still trying; ``save_failed`` after 10 min of failed saves.
#: If the sign-in in memory runs out first, the connector signs out instead (the signed_out card and push).
SAVE_NOTES = {
    "save_pending": ("info", "The hub is saving a new SmartHQ sign-in. Laundry alerts aren't affected."),
    "save_failed": ("warn", "The hub can't save its SmartHQ sign-in, but laundry alerts still work. It keeps trying; "
                            "if it can't, you'll be asked to sign in again."),
}
#: The sign-in in memory ran out while the hub still couldn't save it (``save_lost``, ux.md v5.12). The connector
#: reports it as needs_mfa with ``last_error`` save_failed and no challenge: its writer keeps trying and the
#: account resumes by itself, so the card offers nothing to tap. When the writer gives up the connector falls
#: to the ordinary signed-out card.
SAVE_LOST = ("Laundry alerts paused", "The hub couldn't save its SmartHQ sign-in, so laundry alerts are paused. "
             "It keeps trying and resumes by itself; you don't need to do anything.")
SAVE_LOST_LINE = "The hub couldn't save its sign-in. It keeps trying and resumes by itself."
#: A challenge this request can no longer tap (review R1).
USED = "This page is out of date: the sign-in was used or opened on another screen. Tap Refresh to update it."
#: Send code got no answer and the attempt moved to the code stage anyway (plan §1.8.1 step 7, ux.md v5.6).
#: A sign-in still finishing (or being started by another screen) when account.js stops polling, unless this page
#: itself tapped Sign in: GE may be on an Accept or Allow step, so nothing here claims a code (review r3 hub 2,
#: ux.md v5.11). The note is info-toned, with a plain-outline Reload button.
FINISHING_AFTER = ("Finishing the sign-in", "The hub is still waiting for GE to finish this step.")
FINISHING_NOTE = "Reload this page in a minute to check."
MAYBE_SENT = ("A code may be on its way", "GE didn't answer, so the hub can't tell if a code was sent. If one "
              "arrives, type it in below. If nothing arrives within a minute, tap Send a new code.")
#: Send code got no answer and the connector kept no code form to check a code against (plan v16.4 §1.8.1 step 7,
#: ux.md v5.8): no code box, only the resend. Used for a tap and for a page load alike.
NO_CODE = ("No code to enter yet", "GE didn't answer, so the hub can't tell if a code was sent. If one arrives, "
           "ignore it: it can't be used here. Tap Send a new code when it's ready.")
#: The code stage says GE didn't answer, but this read has no tap to say whether that was Send code or Sign in
#: (review round 3): neither "a code may be on its way" nor "code sent" is known. ux.md v5.7 §3.
UNSURE = ("Sign-in not finished", "GE didn't answer the hub's last step, so the sign-in isn't finished. If you have "
          "a code from the email, type it in below. If nothing arrives within a minute, tap Send a new code.")
#: ``error`` (the hub knows nothing was sent, review A5) per tapped action; anything that may have gone out
#: is ``no_answer`` and keeps its note above.
ERROR_NOTES_BY_ACTION = {
    "mfa_send": ("bad", "Code not sent: something went wrong on the hub. Try again."),
    "mfa_verify": ("bad", "Not signed in yet: something went wrong on the hub. Try again with the same code."),
    "accept": ("bad", "That didn't go through, and nothing was sent. Try again."),
}
#: The state's own result line (``last_error``).
ERROR_NOTES = {
    "wrong_code": ("bad", "That code didn't work. One more try: check it's the newest code from GE."),
    "expired": ("bad", "That code has expired. Send a new one."),
    "too_many": ("bad", "That code didn't work twice. Send a new one."),
    "send_failed": OUTCOME_NOTES["send_failed"],
    "no_answer": NO_ANSWER_NOTES["mfa_send"],
}
ICONS = {"info": "fa-circle-info", "bad": "fa-circle-xmark", "warn": "fa-hourglass-half"}


def clock(ts):
    """``4:05 PM PST`` in the hub's time zone."""
    from datetime import datetime, timezone as tz

    from django.utils import dateformat

    # Non-breaking spaces: the time never wraps apart on a phone (ux review B11).
    return dateformat.format(timezone.localtime(datetime.fromtimestamp(ts, tz.utc)), "g:i A T").replace(" ", "\u00a0")


def when(ts):
    """``{clock}``, or ``tomorrow at {clock}`` when it falls after midnight (ux.md §8.17)."""
    from datetime import datetime, timezone as tz

    day = timezone.localtime(datetime.fromtimestamp(ts, tz.utc)).date()
    return clock(ts) if day <= timezone.localdate() else f"tomorrow at {clock(ts)}"


def _note(tone, text):
    return {"tone": tone, "icon": ICONS.get(tone, "fa-circle-info"), "text": text}


def _no_answer(tapped, state):
    tone, text = NO_ANSWER_NOTES.get(tapped, NO_ANSWER_NOTES["accept"])
    return tone, text.replace("{button}", "Allow" if state == "needs_consent" else "Accept")


#: GE terms pages the account card may link to (plan §1.7.1): exact URLs, added only after review. Empty until
#: the real link is recorded, so no "Read GE's terms ›" link is drawn before then.
GE_TERMS_LINKS = frozenset()


def _terms_link(url):
    """Whether ``url`` may be drawn as the terms link: exactly a reviewed entry, ``https``, no userinfo, query
    or fragment."""
    if not isinstance(url, str) or url not in GE_TERMS_LINKS:
        return False
    u = urlsplit(url)
    return u.scheme == "https" and bool(u.hostname) and "@" not in u.netloc and not u.query and not u.fragment


def card(state, *, label, app_id, configured=True, admin=True, lan=True, outcome=None, tapped=None, via=None, now=None,
         usable=True, expires=None):
    """What the account card shows for ``state`` (None: the app couldn't be asked) as plain values for
    ``hub_settings/_account_card.html``: icon, tone, heading, text, at most one button (with the time it
    re-enables), the code row, a reload button, notes and the challenge its buttons send. ``tapped``: the
    action whose ``outcome`` this is.

    Not :func:`account_admin` (a wall screen): the app was never asked (review A1), so the card carries no
    account data at all: no state, note, challenge or link."""
    from django.urls import reverse

    now = time.time() if now is None else now
    c = {"icon": "fa-user", "tone": "", "head": "Not signed in", "text": READY, "button": None, "code": None,
         "link": None, "reload": False, "notes": [], "challenge": "", "state": "", "lan_off": False,
         "spin": False, "terms": None}
    if not admin:
        c.update(head="SmartHQ account", text="Open this page on a phone or computer to see the sign-in.")
        return c
    if state is None:
        c.update(head="Can't check the sign-in", text=f"The {label} app isn't running.",
                 link={"label": "Start it in Apps", "url": reverse("hub_settings_app_manage", args=[app_id])})
        if outcome == "no_answer":
            # The redraw after a lost answer couldn't read the app: the tap's uncertainty stays (review R2).
            c["notes"].append(_note(*_no_answer(tapped, "")))
        return c
    c["state"], c["challenge"] = state.state, state.challenge
    # A challenge's tap window (review R1): when a wait outlives it, account.js reads the card again instead of
    # re-enabling a button the hub would refuse. The per-action lost-answer lines, for a redraw that can't read.
    c["expires"] = expires
    c["lost"] = json.dumps({**{a: _no_answer(a, state.state)[1] for a in NO_ANSWER_NOTES}, "used": USED})
    wait = max((t for t in (state.hold_until, state.retry_at) if t and t > now), default=None)
    err = state.last_error
    in_code = state.state == "needs_mfa" and state.mfa_stage == "code"
    # The tap this answers decides (review round 3): only a Send code can leave a code that may be on its way; a
    # Sign in that got no answer is still "Code sent" with its own note. A read with no tap can't tell the two.
    maybe_sent = in_code and tapped == "mfa_send" and (err == "no_answer" or outcome == "no_answer")
    unsure = in_code and not tapped and err == "no_answer"
    # No code form to type into (ux.md v5.8): the connector says GE didn't answer Send code, or this Send code tap
    # itself may have reached the app and got no answer (lead ruling a: an uncertain dispatch is no_answer, never
    # "didn't go through"). No automatic resend either way; a definite refusal before dispatch is ``error``.
    no_code = state.state == "needs_mfa" and state.mfa_stage != "code" and (
        err == "no_answer" or (tapped == "mfa_send" and outcome == "no_answer"))

    def button(text, action, primary=True):
        b = {"label": text, "action": action, "primary": primary, "until": None, "ready": text}
        if wait:
            b.update(until=wait, label=f"{text} at {clock(wait)}")
        c["button"] = b

    s = state.state
    if not configured:
        c["text"] = "Enter the SmartHQ email and password above and tap Save. Then send the code here."
        c["button"] = {"label": "Send code", "action": "", "primary": True, "until": None, "ready": "Send code",
                       "disabled": True}
        return c
    if s == "ok":
        c.update(icon="fa-check", tone="ok", head=f"Signed in as {state.email}".strip(),
                 text="The hub stays signed in. Changing the email or password above signs it out.")
        if err in SAVE_NOTES:
            c["notes"].append(_note(*SAVE_NOTES[err]))
    elif s == "finishing":
        # Checking first (account.js polls for 60 s, the tapped button kept busy); the reload note and button
        # are drawn hidden and shown when that window ends (review A9, B15).
        c.update(icon="fa-envelope", head="Checking the sign-in\u2026", text="This takes a few seconds.", spin=True,
                 reload=True)
        # When the window ends the spinner stops and the card reads as Code sent again (ux review U1).
        if "mfa_verify" in (tapped, via):
            c["after"] = {"head": "Code sent", "text": SENT}
            c["notes"].append({**_note("warn", "GE took the code. The hub is still finishing the sign-in; reload "
                                               "this page in a minute to check."), "after_poll": True})
        else:  # an Accept or Allow step, or a read that can't tell (review r3 hub 2)
            c["after"] = {"head": FINISHING_AFTER[0], "text": FINISHING_AFTER[1]}
            c["notes"].append({**_note("info", FINISHING_NOTE), "after_poll": True})
    elif s in ("needs_terms", "needs_consent"):
        terms = s == "needs_terms"
        who = state.email or "the account"
        if terms and _terms_link(state.terms_url):
            c["terms"] = state.terms_url
        c.update(icon="fa-file-signature", tone="warn",
                 head="GE needs you to accept its terms" if terms else "GE needs you to allow the hub",
                 text=(f"GE won't share your machines with the hub until {who} accepts GE's updated terms. "
                       "Accepting here is the same as tapping Accept in the SmartHQ app.") if terms else
                 (f"GE won't share your machines with the hub until {who} allows it to use the SmartHQ account. "
                  "Allowing here is the same as tapping Allow in the SmartHQ app."))
        button("Accept" if terms else "Allow", "accept")
    elif s == "refused":
        c.update(icon="fa-lock", head="SmartHQ is refusing sign-ins",
                 text=f"The hub tries again by itself at {clock(state.retry_at)}." if state.retry_at else
                 "The hub tries again by itself later.")
    elif s == "starting":
        # Another screen's tap is under way (no challenge here): account.js polls for 60 s, then stops the
        # spinner and offers Reload, as for finishing (review r3 hub 2).
        c.update(head="Checking the sign-in\u2026", text="This takes a few seconds.", spin=True, reload=True)
        c["after"] = {"head": FINISHING_AFTER[0], "text": FINISHING_AFTER[1]}
        c["notes"].append({**_note("info", FINISHING_NOTE), "after_poll": True})
    elif s == "mfa_locked":
        until = state.hold_until or wait
        c.update(icon="fa-lock", head="GE has paused sign-ins",
                 text="GE stopped accepting codes for this account for now."
                 + (f" You can send a new code at {clock(until)}." if until else ""))
        button("Send code", "mfa_send")
    elif s == "mfa_unsupported":
        c.update(icon="fa-triangle-exclamation", tone="warn", head="Can't sign in from the hub",
                 text="SmartHQ asked for a sign-in step the hub doesn't know. Sign in once in the SmartHQ app on "
                      "your phone, then tap Send code again.")
        button("Send code", "mfa_send")
    elif s == "bad_credentials":
        button("Send code", "mfa_send")
        c["notes"].append(_note("bad", "GE refused the email or password. Check them above, tap Save, then send "
                                       "the code again."))
    elif s == "needs_mfa" and err == "save_failed":  # save_lost: no button, before any no-code card (ux.md v5.12)
        c.update(icon="fa-triangle-exclamation", tone="warn", head=SAVE_LOST[0], text=SAVE_LOST[1])
    elif s == "needs_mfa" and state.mfa_stage == "code" and err not in ("expired", "too_many"):
        c.update(icon="fa-envelope", head="Code sent", text=SENT)
        if maybe_sent:
            c.update(head=MAYBE_SENT[0], text=MAYBE_SENT[1])
        elif unsure:
            c.update(head=UNSURE[0], text=UNSURE[1])
        resend = state.resend_at if state.resend_at and state.resend_at > now else None
        if wait and err in ("too_soon", "daily_limit"):
            # The tap's own wait governs the resend it answered, over a resend_at read before it (review R4).
            resend = max(resend or 0, wait)
            c["notes"].append(_note("warn", (
                f"You can send another code at {clock(wait)}." if err == "too_soon" else  # a resend cooldown
                "The hub signs in to SmartHQ at most 3 times a day so GE doesn't block it. You can send a code "
                f"again at {when(wait)}.")))
        # A short wait counts down; a long one names the time.
        long = bool(resend and resend - now > 600)
        c["code"] = {"resend_at": resend, "count": not long,
                     "resend_label": f"Send a new code at {clock(resend)}" if long else "Send a new code",
                     "until": wait if err == "busy" else None,
                     "sign": f"Sign in at {clock(wait)}" if wait and err == "busy" else "Sign in"}
        if err == "busy" and wait:
            c.update(icon="fa-clock", head="GE asked the hub to wait",
                     text=f"GE is getting too many requests right now. You can try again at {when(wait)}.")
        elif err in ERROR_NOTES and not (err == "no_answer" and in_code):  # the heading or the tap's note says it
            c["notes"].append(_note(*ERROR_NOTES[err]))
    elif no_code:
        c.update(icon="fa-envelope", head=NO_CODE[0], text=NO_CODE[1])
        resend = max([t for t in (state.resend_at, wait) if t and t > now], default=None)
        b = {"label": "Send a new code", "action": "mfa_send", "primary": True, "until": None,
             "ready": "Send a new code"}
        if resend:
            # A short wait counts down, a long one (the password gap) names the time, as in the code row.
            if resend - now > 600:
                b.update(until=resend, label=f"Send a new code at {clock(resend)}")
            else:
                left = max(0, math.ceil(resend - now))
                b.update(until=resend, count="Send a new code in",
                         label=f"Send a new code in {left // 60}:{left % 60:02d}")
        c["button"] = b
    elif s == "needs_mfa":
        if state.mfa_reason == "signed_out":
            c.update(icon="fa-triangle-exclamation", tone="warn", head="Sign in again",
                     text="GE signed the hub out, so laundry alerts are paused. Send a code to sign back in.")
        again = err in ("expired", "too_many")
        if again:
            c["text"] = "The code can't be used any more."
        if err == "daily_limit" and wait:
            c.update(icon="fa-clock", head="Too many sign-ins today",
                     text="The hub signs in to SmartHQ at most 3 times a day so GE doesn't block it. You can send "
                          f"a code again at {when(wait)}.")
        elif err == "busy" and wait:
            c.update(icon="fa-clock", head="GE asked the hub to wait",
                     text=f"GE is getting too many requests right now. You can try again at {when(wait)}.")
        elif err == "too_soon" and wait:
            c["text"] = f"The hub signed in to SmartHQ a few minutes ago. You can send another code at {clock(wait)}."
        elif err in ERROR_NOTES:
            c["notes"].append(_note(*ERROR_NOTES[err]))
        button("Send code again" if again else "Send code", "mfa_send")
    if outcome == "error":
        pick = ERROR_NOTES_BY_ACTION.get(tapped, ERROR_NOTES_BY_ACTION["accept"])
    elif outcome == "no_answer":
        pick = None if maybe_sent or no_code else _no_answer(tapped, s)
        # The state's own GE-didn't-answer line would repeat this one in other words.
        c["notes"] = [x for x in c["notes"] if x["text"] != _note(*ERROR_NOTES["no_answer"])["text"]]
    else:
        pick = OUTCOME_NOTES.get(outcome)
    if pick:
        n = _note(*pick)
        if all(x["text"] != n["text"] for x in c["notes"]):
            c["notes"].insert(0, n)
    needs_code = (c["button"] or {}).get("action") == "mfa_send" or c["code"] is not None
    if needs_code and not lan:
        c.update(button=None, code=None, text="Sign-in needs a code from GE.", lan_off=True)
        if c["head"] == "Code sent":
            c.update(icon="fa-user", head="Not signed in")
    elif not usable and c["challenge"] and (c["button"] or c["code"]):
        # Its challenge was used, ran out or belongs to another screen (review R1): no tap the hub would refuse.
        # Refresh reads the account again, which brings a new challenge; the old row is never re-armed.
        c["notes"].append(_note("info", USED))
        c["button"] = {"label": "Refresh", "action": "", "primary": False, "until": None, "ready": "Refresh",
                       "refresh": True}
        if c["code"]:
            c["code"].update(locked=True, until=None, resend_at=None, count=False, resend_label="Send a new code",
                             sign="Sign in")
        c["locked"] = True
    return c


# -- the Machines card (ux.md v5.3 §4, plan §0.5.3) --------------------------------------------------------

def machine_rows(install, serials):
    """One row per machine on the account (``serials``, from :func:`machines`): the connector's proposals
    and its appliances bound to ``install``, by name. ``row`` is ``p<proposal pk>`` (off) or
    ``a<appliance pk>`` (on, with its binding as ``gen``); ``stamp`` is what an On is checked against."""
    from appliances import connector_ops
    from appliances.models import ApplianceProposal, Binding

    keep = set(serials or ())
    rows = []
    for p in ApplianceProposal.objects.filter(install_id=install.pk, app_id=install.app_id, local_id__in=keep):
        rows.append({"row": f"p{p.pk}", "name": p.name, "model": (p.identity or {}).get("model") or "", "on": False,
                     "stamp": connector_ops.connect_stamp(p, install), "gen": ""})
    for b in (Binding.objects.select_related("appliance")
              .filter(install_id=install.pk, until__isnull=True, appliance__source_app=install.app_id,
                      appliance__local_id__in=keep, appliance__remove_requested_at__isnull=True)):
        a = b.appliance
        rows.append({"row": f"a{a.pk}", "name": a.name, "model": (a.identity or {}).get("model") or "", "on": True,
                     "stamp": "", "gen": b.pk})
    return sorted(rows, key=lambda r: (r["name"].lower(), r["row"]))


def machines_card(install, state, rev, *, admin=True, outcome=None, failed=""):
    """What the Machines card shows: ``rows`` (None: signed out or unknown, the one-line message) and notes.
    Rows only for a list the account gives now, for the credentials saved now (review A3): a signed-in
    state whose list is missing or for older credentials shows the sign-in line, never "no machines"."""
    serials = machines(state, rev)
    c = {"rows": None, "notes": [], "admin": admin,
         "empty": "Sign in above to see the machines on this SmartHQ account."}
    if not admin:  # a wall screen: the app was never asked (review A1)
        c["empty"] = "Open this page on a phone or computer to pick the machines."
        return c
    if serials is not None:
        c["rows"] = machine_rows(install, serials) if serials else []
        c["empty"] = "No laundry machines on this SmartHQ account yet. New ones show here within 10 minutes."
    if outcome == "stale":
        c["notes"].append(_note("info", "This list changed in the meantime. Here's where it is now."))
    elif outcome == "failed" and failed:
        c["notes"].append(_note("bad", f"Couldn't change {failed}. Try again."))
    return c


def connectors_line(install, state, rev, label):
    """Settings → Connectors: ``{head, line, warn}`` for an account connector's card (ux.md §5)."""
    from appliances import bindings

    if state is None:
        return {"head": "Can't check the sign-in", "line": f"The {label} app isn't running.", "warn": False}
    s = state.state
    if s == "ok":
        serials = machines(state, rev) or ()
        n = bindings.bound_to(install).filter(local_id__in=serials).count() if serials else 0
        total = len(serials)
        line = ("Not listening to any machines yet." if n == 0 else "Listening to 1 machine." if total == 1
                else f"Listening to {n} of {total} machines.")
        if state.last_error == "save_failed":
            return {"head": f"Signed in as {state.email}".strip(),
                    "line": "Signed in, but the hub can't save its sign-in.", "warn": True}
        return {"head": f"Signed in as {state.email}".strip(), "line": line, "warn": False}
    if s in ("needs_terms", "needs_consent"):
        return {"head": "Sign in again", "line": "GE needs its terms accepted, so laundry alerts are paused.",
                "warn": True}
    if s == "bad_credentials":
        return {"head": "Sign in again", "line": "GE refused the email or password.", "warn": True}
    if s == "needs_mfa" and state.last_error == "save_failed":  # save_lost (ux.md v5.12)
        return {"head": SAVE_LOST[0], "line": SAVE_LOST_LINE, "warn": True}
    if s in ("mfa_locked", "mfa_unsupported", "refused") or state.mfa_reason == "signed_out":
        return {"head": "Sign in again", "line": "GE signed the hub out, so laundry alerts are paused.", "warn": True}
    return {"head": "Not signed in", "line": "Sign in and pick the machines in its settings.", "warn": False}