"""S14 screen confirmation (M5 H2 §5): a ``confirm: "screen"`` control is sent only after a person held
the button on the hub's own sheet.

``POST /_bdh/confirm/prepare`` (from the shell's ``embed-host.js``, when the app frame asks
``bdh.confirm``) re-resolves the principal, checks the grant, sharing and the contract, and stores a
:class:`~appliances.models.Confirmation` bound to the session, the calling install's generation, the
appliance's binding generation and auth epoch, and the value. It answers the sheet's text (always the
hub's words, never the app's).

``POST /_bdh/confirm/<id>/redeem`` (after the hold) submits the command itself through
:func:`pipeline.accept` with ``via="screen"`` and a :class:`ScreenGate`. The gate takes the locks
:class:`~.consumer.FinalPrincipal` takes, in its order (the guest list ``FOR SHARE``, then the caller's and
the connector's installs in ONE pk-ordered ``lock_installs``), before accept takes the appliance's; then,
under them, re-checks the session, the caller, the grant and sharing, and uses the confirmation with one
conditional UPDATE (pending, unexpired, same session, same user, the binding generation and auth epoch
still current, the same value). Exactly one redeem wins.

Both refuse while appliance control is paused (§11): the sheet never opens.
"""
import hashlib
import logging
import types
import uuid
from datetime import timedelta

from django.db import transaction
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from bdh_sdk import appliance_contracts as contracts

from . import access, principals, quiesce, results
from .common import ADMIN, GUEST

log = logging.getLogger(__name__)

#: A prepared confirmation is good for this long (seam S14).
TTL = timedelta(seconds=60)
OP = "confirm.prepare"


def _session_hash(sk):
    return hashlib.sha256(("bdh.confirm:" + (sk or "")).encode()).hexdigest()


def _no(code, status, **extra):
    resp = JsonResponse({"ok": False, "error": code, **extra}, status=status)
    resp["Cache-Control"] = "no-store"
    return resp


def _yes(**body):
    resp = JsonResponse({"ok": True, **body})
    resp["Cache-Control"] = "no-store"
    return resp


def _guard(request):
    """The browser boundary, as the page ticket's (``broker.ticket_views``): POST, CSRF, the hub's own
    origin, a session that still exists. ``(session_key, principal)`` or a refusal response."""
    from broker import ticket_views
    from hub import guest_access

    if request.method != "POST":
        return None, _no("method_not_allowed", 405)
    if not ticket_views._csrf_ok(request):
        # An ended session fails CSRF first (its token lives in the session): answered as hub/csrf.py
        # answers every fetch, so the sheet's hubReply says "Sign in again." when it is that.
        user = getattr(request, "user", None)
        return None, _no("csrf_failed", 403, signed_in=bool(user and user.is_authenticated))
    if not ticket_views._same_origin(request):
        return None, _no("bad_origin", 403)
    sk = ticket_views._session(request)
    if not sk:
        return None, _no("not_signed_in", 401, signed_in=False)
    return (sk, guest_access.principal_for(request.user, sk)), None


def _contract(appliance):
    """The contract a command would be checked against: the admitted effective one for a connector
    appliance (no base fallback), else the appliance's own."""
    from .common import EXECUTE, contract_of, transport_for

    if transport_for(appliance) == EXECUTE:
        from . import execute_path

        return execute_path.effective_contract(appliance)
    return contract_of(appliance)


#: Known plain equivalents of a value, for the sheet's second line (UX rule 11: only when one is known).
#: Empty: a PetKit portion's size depends on the feeder's settings, which the hub doesn't read.
EQUIVALENTS = {}


def equivalent(control, value):
    """The known equivalent of ``value``, or "". A structured value (a schedule edit's dict or list) has none,
    and is never used as a key: it isn't hashable."""
    if isinstance(value, (dict, list)):
        return ""
    try:
        return EQUIVALENTS.get((control, value), "")
    except TypeError:
        return ""


def hold_words(appliance, ctl, control, value):
    """The hold button's words: the action and its amount ("Feed 1 portion", "Feed 2 portions"); the
    action alone when its value isn't a number (a schedule edit, a toggle reads its own words)."""
    label = (ctl.label or control) if ctl is not None else control
    if ctl is not None and ctl.type == "bool":
        return results.value_words(appliance, control, value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{label} {results.value_words(appliance, control, value)}"
    return label


def sheet(appliance, ctl, control, value, app_name="", by_voice=False):
    """The sheet's words, from the hub (UX rule 11, ui-surfaces confirm sheet): ``{eyebrow, title, line,
    hold, pending}``. The eyebrow is the app ("PetKit", "PetKit · From voice"), the heading the appliance,
    the amount is on the hold button; ``line`` only for a known equivalent ("¼ cup"), else empty."""
    eyebrow = (app_name or "") + (" · From voice" if by_voice and app_name else "From voice" if by_voice else "")
    return {"eyebrow": eyebrow, "title": appliance.name, "line": equivalent(control, value),
            "hold": hold_words(appliance, ctl, control, value), "pending": "Sending…"}


def _via(request):
    """How the ask started, for the eyebrow only ("voice" or ""): words, never a permission."""
    import json

    try:
        via = json.loads(request.body or b"{}").get("via")
    except (ValueError, AttributeError):
        return ""
    return via if via == "voice" else ""


@csrf_exempt  # checked in _guard, so a failure answers in the seam's words
def prepare(request):
    from broker import ticket_views
    from broker.models import AppInstall
    from hub import guest_access

    from ..models import Appliance

    guard, refusal = _guard(request)
    if refusal is not None:
        return refusal
    sk, who = guard
    try:
        app_id, key, control, value, request_id = ticket_views._body(request)
    except (ValueError, TypeError):
        return _no("bad_request", 400)
    if quiesce.is_paused():
        # §11: no sheet while paused. The guest-safe words, whoever asks.
        return _no("paused", 409, message=results.PAUSED_GUEST)
    install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
    if install is None or not guest_access.allowed(app_id, who):
        return _no("unknown_app", 404)
    appliance = Appliance.objects.filter(key=key, remove_requested_at__isnull=True).first()
    shares = access.shared_list()
    if (appliance is None
            or not access.visible(install, access.CONTROL, appliance, shares=shares, control=control,
                                  principal=access.control_principal(access.ADMIN_P if who.admin else access.GUEST_P))
            or (not who.admin and not access.guest_target(appliance, shares))):
        return _no("not_granted", 403)
    with transaction.atomic():
        snap = _snapshot(appliance.pk, control, value)
        if isinstance(snap, str):
            return _no(snap, _REFUSALS[snap])
        appliance, contract, ctl, value, gen, ep, authority = snap
        if not who.admin and not ctl.guest:
            return _no("guest_not_allowed", 403, message=results.reason_line("guest_not_allowed", "appliance"))
        if not ticket_views.limiter.allow(f"session:{sk}", OP):
            return _no("rate_limited", 429, retry_after=ticket_views.limiter.retry_after(f"session:{sk}", OP))
        now = timezone.now()
        conf = _create(sk, who, install, key, control, value, request_id, gen, ep, authority, now)
    log.info("appliances: confirmation %s prepared for %s.%s", str(conf.id)[:8], key, control)
    from broker.names import install_name

    by_voice = _via(request) == "voice"
    return _yes(id=str(conf.id), expires_in=int(TTL.total_seconds()),
                sheet=sheet(appliance, ctl, control, value, app_name=install_name(install), by_voice=by_voice),
                redeem=reverse("confirm_redeem", args=[conf.id]), cancel=reverse("confirm_cancel", args=[conf.id]))


#: ``prepare``'s refusals from the snapshot, with their HTTP status.
_REFUSALS = {"not_granted": 403, "unknown_control": 404, "invalid_value": 400, "not_needed": 409}


def _snapshot(appliance_pk, control, value):
    """ONE snapshot, under the appliance's lock (review r1-2): the binding generation and auth epoch (the
    epoch row ``FOR SHARE``), then the contract the sheet, the normalized value and the authority digest
    all come from. A refusal code, or ``(appliance, contract, ctl, value, gen, epoch, authority)``."""
    from . import epoch, pipeline
    from .common import authority_digest

    locked = pipeline._lock_appliance(appliance_pk)
    if locked is None:
        return "not_granted"
    gen, ep = epoch.share(locked.pk)
    if not epoch.usable((gen, ep)):
        return "not_granted"
    contract = _contract(locked)
    ctl = (contract.controls or {}).get(control) if contract is not None else None
    if ctl is None:
        return "unknown_control"
    try:
        value = contracts.check_command(contract, control, value)
    except contracts.CommandError:
        return "invalid_value"
    if ctl.confirm != "screen":
        return "not_needed"  # the app should use a page ticket
    return locked, contract, ctl, value, gen, ep, authority_digest(contract)


def _create(sk, who, install, key, control, value, request_id, gen, ep, authority, now):
    from ..models import Confirmation

    return Confirmation.objects.create(
        id=uuid.uuid4(), session_hash=_session_hash(sk), user_id=who.user_id if who.admin else None,
        principal_class=ADMIN if who.admin else GUEST, principal_ref=principals.seal(sk), install_id=install.pk,
        install_gen=install.generation, binding_gen=gen, auth_epoch=ep, appliance_key=key, control=control,
        value=value, value_digest=contracts.value_digest(key, control, value), request_id=request_id,
        state=Confirmation.PENDING, expires=now + TTL, created=now, authority=authority)


class ScreenGate:
    """The redeem's part of the accept transaction (:func:`pipeline.accept`'s ``gate``)."""

    def __init__(self, conf, sk, views, app_name, app_id):
        self.conf, self.sk, self.views = conf, sk, views
        self.app_name = app_name
        self.install = types.SimpleNamespace(pk=conf.install_id, app_id=app_id, auth=(conf.install_gen or 0,))
        self.guest = conf.principal_class == GUEST
        self.control = conf.control
        self.restarted = False
        self.until = None
        self.rows, self.shares, self.target_pk = {}, None, None
        self.moved = False

    def before(self, appliance):
        """FinalPrincipal's locks, in its order, before the appliance's: the guest list ``FOR SHARE``, then
        the caller's and the connector's installs in ONE pk-ordered ``lock_installs``."""
        from hub import guest_access

        self.shares = guest_access.share_row_for_share()
        self.target_pk = access.connector_of(appliance.pk)[0]
        self.rows = access.lock_installs({self.conf.install_id, self.target_pk})

    def credential(self, appliance, now):
        """The session was checked against the confirmation before accept (``redeem``): nothing more here."""
        return None

    def caller_id(self):
        """The same caller as the page ticket this session would mint (M8 §2.3.1): a sheet redeemed by
        another session never gets this session's receipt for the request id."""
        from broker import visitor

        from . import pipeline

        return pipeline.caller_digest(self.conf.user_id, self.conf.principal_class, visitor.vid(self.sk))

    def check(self, appliance, value, now):
        """Under the locks, after the epoch share: the caller, the grant, sharing, the session, then the
        confirmation used with one conditional UPDATE. A reason returned is refused and not recorded."""
        from ..models import Confirmation
        from . import epoch
        from .common import authority_digest
        from .consumer import _caller_ok, _shim

        conf = self.conf
        row = self.rows.get(conf.install_id)
        if not _caller_ok(row, conf.install_gen):
            return "not_granted"
        if self.target_pk != access.connector_of(appliance.pk)[0]:
            if not self.restarted:
                from .pipeline import Restart

                raise Restart()
            self.moved = True
            return "not_granted"
        if not access.visible(_shim(row), access.CONTROL, appliance, shares=self.shares, control=conf.control,
                              principal=access.control_principal(conf.principal_class)):
            return "not_granted"
        if self.guest and not access.normal(appliance):
            return "not_granted"
        if contracts.value_digest(appliance.key, conf.control, value) != conf.value_digest:
            return "bad_ticket"
        # The person confirmed a sheet read from one authority: only that exact authority may send it.
        contract = _contract(appliance)
        if not conf.authority or contract is None or authority_digest(contract) != conf.authority:
            return "authority_changed"
        try:
            self.until = principals.hold(self.sk, conf.user_id, conf.principal_class, now)
        except principals.Gone:
            return "bad_ticket"
        gen, ep = epoch.share(appliance.pk)
        used = Confirmation.objects.filter(
            pk=conf.pk, state=Confirmation.PENDING, expires__gt=now, session_hash=_session_hash(self.sk),
            user_id=conf.user_id, binding_gen=gen, auth_epoch=ep, value_digest=conf.value_digest,
        ).update(state=Confirmation.USED, used_at=now)
        if used != 1:
            return "bad_ticket"
        return None

    def fields(self):
        return {"install_gen": self.conf.install_gen, "app_name": (self.app_name or "")[:80],
                "principal_until": self.until, "principal_ref": principals.seal(self.sk)}

    def recorded(self, appliance):
        if not self.guest:
            return []
        from . import policy

        if self.moved or not policy.guest_ok(self.rows.get(self.conf.install_id), self.rows.get(self.target_pk),
                                             appliance, self.shares, self.views):
            return ["not_shared"]
        return []


def _refused_words(reason, appliance):
    device = (appliance.name if appliance is not None else "appliance")
    if reason == "paused":
        return results.PAUSED_GUEST
    return results.reason_line(reason, device) or "It wasn't sent."


@csrf_exempt
def redeem(request, conf_id):
    from broker.models import AppInstall
    from broker.names import install_name
    from django.contrib.auth import get_user_model

    from ..models import Appliance, Confirmation
    from . import pipeline

    guard, refusal = _guard(request)
    if refusal is not None:
        return refusal
    sk, who = guard
    conf = Confirmation.objects.filter(pk=conf_id).first()
    if conf is None or conf.session_hash != _session_hash(sk) or conf.state != Confirmation.PENDING:
        return _no("refused", 409, reason="bad_ticket", message=results.reason_line("bad_ticket", ""))
    if quiesce.is_paused():
        Confirmation.objects.filter(pk=conf.pk, state=Confirmation.PENDING).update(state=Confirmation.CANCELLED)
        return _no("refused", 409, reason="paused", message=results.PAUSED_GUEST)
    appliance = Appliance.objects.filter(key=conf.appliance_key, remove_requested_at__isnull=True).first()
    install = AppInstall.objects.filter(pk=conf.install_id).first()
    if appliance is None or install is None:
        return _no("refused", 409, reason="not_granted", message=_refused_words("not_granted", appliance))
    views = None
    if conf.principal_class == GUEST:
        from hub import guest_access

        views = guest_access.views_uncached()  # never under the locks
    user = get_user_model().objects.filter(pk=conf.user_id).first() if conf.user_id else None
    gate = ScreenGate(conf, sk, views, install_name(install), install.app_id)
    try:
        cmd = pipeline.accept(
            appliance, conf.control, conf.value, user=user, principal_class=conf.principal_class, via="screen",
            origin="hub", request_id=conf.request_id, scope=f"inst:{install.pk}",
            label=(getattr(user, "first_name", "") or "") if conf.principal_class == ADMIN else "",
            install_id=install.pk, app_id=install.app_id, confirmation_id=conf.pk, gate=gate)
    except Appliance.DoesNotExist:
        return _no("refused", 409, reason="not_granted", message=_refused_words("not_granted", None))
    if cmd.state == "refused":
        reason = results.wire_reason(cmd, 2)
        return _no("refused", 409, reason=reason, message=_refused_words(reason, appliance))
    Confirmation.objects.filter(pk=conf.pk).update(command_id=cmd.command_id)
    return _yes(command_id=str(cmd.command_id))


@csrf_exempt
def cancel(request, conf_id):
    """The sheet's Cancel: the confirmation can't be redeemed any more."""
    from ..models import Confirmation

    guard, refusal = _guard(request)
    if refusal is not None:
        return refusal
    sk, _who = guard
    Confirmation.objects.filter(pk=conf_id, session_hash=_session_hash(sk), state=Confirmation.PENDING).update(
        state=Confirmation.CANCELLED)
    return _yes()


def expire(now=None):
    """Drop confirmations past their time (called from the sweep's orphan pass)."""
    from ..models import Confirmation

    now = now or timezone.now()
    return Confirmation.objects.filter(expires__lt=now - timedelta(hours=1)).delete()[0]

