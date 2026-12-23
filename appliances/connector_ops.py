"""The connector-side broker ops of seam S4 (M5): ``appliances.register``, ``mine``, ``describe`` and
``preflight``.

- ``register`` proposes a device the connector found. Nothing is read, alerted on or commanded until an
  admin connects it in Settings → Connectors (:func:`connect`); the hub assigns the key. Idempotent per
  (app, local id); at most :data:`MAX_PER_INSTALL` per install; an ignored one is refused for good.
- ``mine`` lists the install's connected appliances (what its ``execute`` and reports may name).
- ``describe`` stores an appliance's dynamic descriptor, checked against its contract.
- ``preflight`` is the pre-write check and the write permit (S15.4, S4), read under the appliance's lock
  and its auth epoch ``FOR SHARE`` (M3's ``control.epoch``): one answer, or the SDK fails closed.

Each op takes ``(install, grants, payload)`` like every broker op and raises ``broker.rpc.OpError``.
"""
import hashlib
import json
import logging
import re
import uuid

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

log = logging.getLogger(__name__)

#: Proposed plus connected appliances one install may have (a runaway connector can't flood Settings).
MAX_PER_INSTALL = 50


def _rpc():
    from broker import rpc

    return rpc


def _connector(install, type_id=None, check_image=True):
    """``install`` if it is an enabled, verified, admitted connector (serving ``type_id``), else
    ``forbidden``. Only a request the broker authenticated (``tokens.authenticate``) gets here.
    ``check_image`` False: the caller checks the running image itself (``preflight``, under its locks)."""
    from broker.remote import is_connector

    from . import bindings

    rpc = _rpc()
    if not getattr(install, "auth", None):
        raise rpc.forbidden("connector ops need an authenticated app token")
    if not is_connector(install.manifest):
        raise rpc.forbidden(f"{install.app_id} isn't a connector")
    if type_id is not None:
        if not bindings.serves(install, type_id):
            return None
    elif check_image and not (install.enabled and bindings.verified(install) and bindings.admitted(install)):
        raise rpc.forbidden(f"{install.app_id}: its running image isn't admitted")
    return install


def _refused(reason):
    return {"status": "refused", "reason": reason}


# -- register ----------------------------------------------------------------------------------------

def register(install, grants, payload):
    from broker import grants as g

    from .models import Appliance, ApplianceProposal, Binding, IgnoredProposal

    rpc = _rpc()
    rpc._require(grants, g.APPLIANCES_REGISTER)
    local_id, type_id, name = payload.get("local_id"), payload.get("type"), payload.get("name")
    extends, identity = payload.get("extends"), payload.get("identity")
    if not isinstance(local_id, str) or not local_id.strip() or len(local_id) > ap.MAX_LOCAL_ID:
        raise rpc.invalid(f"local_id must be a string of 1-{ap.MAX_LOCAL_ID} characters")
    try:
        ap._text("appliance name", name, ap.MAX_TITLE)
        identity = ap.check_identity(identity) if identity is not None else {}
    except ValueError as exc:
        raise rpc.invalid(str(exc)) from None
    if type_id not in contracts.BASE:
        return _refused("unknown_type")
    if _connector(install, type_id) is None:
        return _refused("unknown_type")  # its manifest doesn't list the type
    from . import bindings, registry

    contract = bindings.contract_for(install, type_id)
    if extends is not None and (extends != contract or not registry.allowed(extends, type_id, install)):
        return _refused("unknown_type")
    app_id, now = install.app_id, timezone.now()
    if IgnoredProposal.objects.filter(app_id=app_id, local_id=local_id).exists():
        return _refused("ignored")
    from broker.models import AppInstall

    with transaction.atomic():
        # The install row first (lock order: install → appliance), so the count below and the insert are
        # one step: concurrent registers of one install queue here and can't pass the cap together.
        if AppInstall.objects.select_for_update().filter(pk=install.pk).first() is None:
            raise rpc.forbidden(f"{app_id} isn't installed")
        appliance = (Appliance.objects.select_for_update().filter(source_app=app_id, local_id=local_id).first())
        if appliance is not None and appliance.remove_requested_at is None and appliance.approved_at is not None:
            active = (Binding.objects.filter(appliance=appliance, until__isnull=True)
                      .values_list("install_id", flat=True).first())
            if active == install.pk:
                return {"status": "connected", "key": appliance.key}
        row = ApplianceProposal.objects.select_for_update().filter(app_id=app_id, local_id=local_id).first()
        fields = {"install_id": install.pk, "publisher": install.publisher or "", "type": type_id,
                  "contract": contract, "name": name, "identity": identity,
                  "appliance_id": appliance.pk if appliance is not None else None}
        if row is None:
            if _count(install) >= MAX_PER_INSTALL:
                return _refused("too_many")
            try:
                with transaction.atomic():
                    ApplianceProposal.objects.create(app_id=app_id, local_id=local_id, created=now, updated=now,
                                                     **fields)
            except IntegrityError:
                pass  # proposed meanwhile: the same answer
            else:
                from broker.models import AuditEntry

                AuditEntry.record(app_id, "appliances.register", True, f"proposed {type_id} {name!r}"[:300])
        elif any(getattr(row, k) != v for k, v in fields.items()):
            for k, v in fields.items():
                setattr(row, k, v)
            row.updated = now
            row.save()
    return {"status": "proposed"}


def _count(install):
    from .models import ApplianceProposal, Binding

    bound = (Binding.objects.filter(install_id=install.pk, until__isnull=True, appliance__local_id__gt="")
             .count())
    return ApplianceProposal.objects.filter(install_id=install.pk).count() + bound


# -- mine --------------------------------------------------------------------------------------------

def mine(install, grants, payload):
    from . import registry
    from .models import Binding

    _connector(install)
    out = []
    rows = (Binding.objects.filter(install_id=install.pk, until__isnull=True,
                                   appliance__remove_requested_at__isnull=True,
                                   appliance__approved_at__isnull=False)
            .select_related("appliance").order_by("appliance__key"))
    for b in rows:
        a = b.appliance
        ref = {"key": a.key, "type": a.type, "name": a.name}
        if contracts.is_extension_id(b.contract) and registry.allowed(b.contract, a.type, install):
            ref["extends"] = b.contract
        if a.local_id:
            ref["local_id"] = a.local_id
        # bdh-sdk 0.68 ApplianceRef.binding_gen: the active binding (a new one on every re-listen), so the
        # connector drops what it held for an earlier one (plan §4.4).
        ref["binding_gen"] = b.pk
        out.append(ref)
    return {"appliances": out}


# -- describe ----------------------------------------------------------------------------------------

def describe(install, grants, payload):
    """Store the appliance's descriptor. Fenced like a report: under the appliance's row lock, the ticket
    captured for the request must still be current and the token the request was signed with must still
    be one the admitted build may run (``apply._lock``), so a descriptor from a build that was swapped or
    a binding that moved is never stored. Commands are checked against it (``control.pipeline``)."""
    from . import apply, registry
    from .models import Appliance

    rpc = _rpc()
    _connector(install, check_image=False)  # rpc._appliance captures the ticket (the image asked once)
    appliance, held = rpc._appliance(install, grants, payload)
    raw = payload.get("descriptor")
    with transaction.atomic():
        try:
            locked, _now = apply._lock(appliance.pk, held, auth=install.auth)
        except apply.Stale:
            raise rpc.OpError("not_found", f"no appliance {appliance.key!r} for this app") from None
        contract = registry.get(locked)
        if contract is None:
            raise rpc.invalid(f"{locked.key}: its contract isn't known")
        try:
            descriptor = contracts.check_descriptor(contract, raw)
        except ValueError as exc:
            raise rpc.invalid(str(exc)) from None
        if descriptor != locked.descriptor:
            Appliance.objects.filter(pk=locked.pk).update(descriptor=descriptor)
    return {"accepted": True}


# -- preflight -----------------------------------------------------------------------------------------

def _gen(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


#: The execute-result levels the hub understands (§13.4): 1 = 0.66 (accepted/refused/uncertain), 2 adds
#: ``confirmed``.
EXECUTE_RESULTS = 2


def results_level(payload):
    """The ``execute_results`` level a preflight declares: 2 only for exactly the integer 2 (or more,
    capped at what the hub knows), else 1."""
    v = payload.get("execute_results")
    if isinstance(v, int) and not isinstance(v, bool) and v >= 2:
        return min(v, EXECUTE_RESULTS)
    return 1


def preflight(install, grants, payload):
    """S15.4 then the S4 permit. ``{"ok": true, "authority"}`` or ``{"ok": false, "reason"}``.

    M5 H2 §3.2: the principal's locks first (``FinalPrincipal.before()``: the guest list FOR SHARE, then the
    caller's and the connector's installs in one pk-ordered lock), then the appliance, its epoch row FOR
    SHARE and its binding (``apply._lock``: the ticket and the token this request was signed with). Then the
    fixed order: an unknown attempt, a caller that isn't the bound connector, a changed authority (the
    generation and epoch, the build the attempt was claimed for), an attempt that isn't the command's
    newest one sending, a passed send-by, then :func:`~.control.execute_path.execute_check`, the same full
    check the claim and the hand-off ran (the write policy with overrides and the quiesce flag, the
    transport, the admitted contract and its authority digest, the live execute approval, the binding, the
    value, the caps, the principal), then the permit taken already. A refusal with no permit taken records
    the true reason on the attempt and the command in the same transaction."""
    from . import apply, bindings
    from .control import consumer, epoch, execute_path
    from .control.common import ACCEPTED, EXECUTE, SENDING, authority_digest
    from .models import Appliance, Command, CommandAttempt

    rpc = _rpc()
    _connector(install, check_image=False)
    try:
        attempt_id = uuid.UUID(str(payload.get("attempt_id")))
    except (TypeError, ValueError, AttributeError):
        raise rpc.invalid("attempt_id must be a UUID") from None
    gen, ep = payload.get("binding_gen"), payload.get("auth_epoch")
    if not _gen(gen) or not _gen(ep):
        raise rpc.invalid("binding_gen and auth_epoch must be whole numbers")

    head = CommandAttempt.objects.filter(pk=attempt_id).select_related("command").first()
    if head is None:
        return no("stale_attempt")
    key = (Appliance.objects.filter(pk=head.command.appliance_id).values_list("key", flat=True).first())
    held = bindings.capture(install, key) if key else None
    if held is None:
        return no("not_bound")
    # Built before the transaction: a guest's views are read with no lock held (no network call under locks).
    principal = consumer.FinalPrincipal.for_command(head.command)
    with transaction.atomic():
        if principal is not None:
            principal.before()
        # The one lock order (control.epoch): the appliance, its epoch row FOR SHARE, then its binding.
        locked = Appliance.objects.select_for_update(of=("self",)).filter(pk=head.command.appliance_id).first()
        if locked is None:
            return no("not_bound")
        now_gen, now_epoch = epoch.share(locked.pk)
        try:
            apply._lock(locked.pk, held, auth=install.auth)
        except apply.Stale:
            return no("not_bound")
        attempt = CommandAttempt.objects.filter(pk=attempt_id).select_related("command").first()
        if attempt is None:
            return no("stale_attempt")
        cmd = attempt.command
        if held.binding != now_gen or cmd.binding_id != now_gen:
            return no("authority_changed")
        if (gen, ep) != (cmd.binding_gen, cmd.auth_epoch) or (gen, ep) != (now_gen, now_epoch):
            return no("authority_changed")
        # The attempt was claimed for one build of the connector; only that build may take its permit.
        if (attempt.image or "") != (held.image or ""):
            return no("authority_changed")
        # A changed authority is reported as such before a stale attempt or a passed deadline (the same
        # check execute_check repeats below): the effective contract's id and its authority digest.
        contract = execute_path.effective_contract(locked)
        if contract is None or contract.id != cmd.contract or authority_digest(contract) != cmd.authority:
            if attempt.outcome == SENDING and cmd.state == ACCEPTED:
                return _refuse_attempt(cmd, attempt, ["authority_changed"], timezone.now())
            return no("authority_changed")
        newest = CommandAttempt.objects.filter(command_id=cmd.pk).order_by("-n").values_list("pk", flat=True).first()
        if (newest != attempt.pk or attempt.outcome != SENDING or attempt.transport != EXECUTE
                or cmd.state != ACCEPTED or attempt.binding_id != now_gen):
            return no("stale_attempt")
        now = timezone.now()
        if now >= min(attempt.send_by, cmd.send_by):
            return _refuse_attempt(cmd, attempt, ["deadline"], now)
        reasons = execute_path.execute_check(cmd, attempt, locked, held, principal, now, exclude=attempt.pk)
        if reasons:
            return _refuse_attempt(cmd, attempt, reasons, now)
        if not Command.objects.filter(pk=cmd.pk, permit_attempt__isnull=True).update(
                permit_attempt=attempt.pk, permitted_at=now):
            return no("already_permitted")
        # §13.4: the execute-result level this generation declares with its permit (0.67: 2, it may answer
        # ``confirmed``). Recorded on the attempt, so only this attempt's answer is read at that level.
        CommandAttempt.objects.filter(pk=attempt.pk).update(preflight_at=now,
                                                            results_level=results_level(payload))
        authority = cmd.authority
    return {"ok": True, "authority": authority}


#: What the connector is told for a hub-side reason (its closed set, ``ap.CONNECTOR_REASONS``); the
#: command itself records the true one.
_TO_CONNECTOR = {"deadline": "deadline", "invalid_value": "invalid_value", "not_bound": "not_bound",
                 "connector_changed": "connector_changed", "authority_changed": "authority_changed",
                 "no_connector": "not_bound"}


def _refuse_attempt(cmd, attempt, reasons, now):
    """A preflight refusal with no permit taken (the caller holds the appliance's lock): the attempt
    ``not_sent`` and the command refused with the true reason, in this transaction."""
    from .control import execute_path, pipeline, policy
    from .control.common import NOT_SENT

    reason = policy.first(reasons)
    if cmd.permit_attempt is None:
        pipeline._attempt(attempt, NOT_SENT, reason)
        execute_path.refuse(cmd, reasons, now)
    return no(_TO_CONNECTOR.get(reason, "authority_changed"))


def no(reason):
    assert reason in ap.CONNECTOR_REASONS, reason
    return {"ok": False, "reason": reason}


# -- Settings → Connectors (the admin's side) ---------------------------------------------------------

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def new_key(app_id, local_id):
    """A free appliance key for (app, local id): ``<app>-<slug>``, with ``-2``, ``-3``... on a clash."""
    from .models import Appliance

    slug = _SLUG_RE.sub("-", f"{app_id}-{local_id}".lower()).strip("-")[:56].strip("-") or "appliance"
    if not slug[0].isalnum():
        slug = "a" + slug
    key, n = slug, 1
    while Appliance.objects.filter(key=key).exists():
        n += 1
        key = f"{slug}-{n}"
    return key


class ConnectError(Exception):
    """Connect couldn't be done; ``code`` says why (shown in plain words on the page)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def connect_stamp(p, install):
    """What the Connect form was rendered against: the proposal as the admin saw it (everything the
    connector can change, and its ``updated`` revision) and the install's identity (attempt, verified and
    admitted image, enabled). :func:`connect` recomputes it under its locks and refuses ``changed`` when
    either moved. "" with no install."""
    if p is None or install is None:
        return ""
    parts = [p.pk, p.app_id, p.local_id, p.install_id, p.type, p.contract, p.identity, p.appliance_id,
             p.updated.isoformat() if p.updated else "", install.pk, str(install.install_attempt),
             install.manifest_image or "", install.admitted_image or "", bool(install.enabled)]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:40]


def _connected(app_id, local_id, install_pk):
    """The appliance (app, local id) became when it is connected and read by ``install_pk``, else None."""
    from .models import Appliance, Binding

    a = Appliance.objects.filter(source_app=app_id, local_id=local_id, approved_at__isnull=False,
                                 remove_requested_at__isnull=True).first()
    if a is None or not Binding.objects.filter(appliance=a, until__isnull=True, install_id=install_pk).exists():
        return None
    return a


def connect(proposal_pk, by, name=None, stamp=None, account_check=None, audit=None):
    """An admin's Connect: the proposal becomes an appliance bound to its install (or the appliance it
    names is bound again and marked connected), named ``name`` (the admin's; the connector's name when
    None). Connecting an ignored one stops ignoring it. Returns the appliance. Raises :class:`ConnectError`
    or ``leases.Busy``.

    ``stamp`` (:func:`connect_stamp` as the page rendered it; the view always passes one, "" when the form
    had none): Connect authorises exactly that proposal and that build, checked under the app's lease, the
    install row lock and the proposal row lock, with ``serves`` checked again there. None: no page (code
    and tests), no stamp check. Idempotent: once the proposal is consumed, Connect again returns the
    appliance it became.

    ``account_check`` ``(serial, machines, machines_cred_rev)``: a Listen On from Settings → <app> (#592,
    plan §0.5.10 item 2). The machines list was read from the app's ``account`` hook outside any lock; under
    the install row lock (the one a credential save takes) the hub's ``cred_rev`` must still be the list's
    and the proposal's serial must be in it, else ``stale`` and nothing is bound. An account connector (its
    manifest has ``account_settings``) binds only with one (review A3): every Connect path must vouch for
    the machine with the account's current list.

    ``audit``: an ``appliance_bind`` entry's detail, recorded in the bind's transaction only when this call
    binds (never on the idempotent return of a Connect that already happened)."""
    from broker import leases
    from broker.models import AppInstall, AuditEntry
    from hub_settings.account import account_keys

    from . import bindings, rules
    from .control import epoch
    from .models import Appliance, ApplianceProposal, Binding, IgnoredProposal

    first = (ApplianceProposal.objects.filter(pk=proposal_pk)
             .values("app_id", "local_id", "install_id", "appliance_id").first())
    if first is None:
        raise ConnectError("gone")
    if name is not None:
        name = name.strip()
        if not name or len(name) > ap.MAX_TITLE:
            raise ConnectError("bad_name")
    with leases.held(first["app_id"], "add"), rules._lock, transaction.atomic():
        # The one lock order (install → appliance → proposal, as register takes them).
        install = AppInstall.objects.select_for_update().filter(pk=first["install_id"], app_id=first["app_id"]).first()
        existing = (Appliance.objects.select_for_update().filter(pk=first["appliance_id"]).first()
                    if first["appliance_id"] else None)
        p = ApplianceProposal.objects.select_for_update().filter(pk=proposal_pk).first()
        if p is None:
            # Consumed meanwhile (a second Connect, a double tap): the appliance it became, once.
            done = _connected(first["app_id"], first["local_id"], first["install_id"])
            if done is None:
                raise ConnectError("gone")
            return done
        if p.appliance_id != first["appliance_id"] or p.install_id != first["install_id"]:
            raise ConnectError("changed")
        if install is None:
            raise ConnectError("not_a_connector")
        if stamp is not None and stamp != connect_stamp(p, install):
            raise ConnectError("changed")
        if account_check is None and account_keys(install):
            raise ConnectError("stale")
        if account_check is not None and not _on_account(install, p, account_check):
            raise ConnectError("stale")
        if not bindings.serves(install, p.type):
            raise ConnectError("not_a_connector")
        if name is not None:
            p.name = name
        IgnoredProposal.objects.filter(app_id=p.app_id, local_id=p.local_id).delete()
        if existing is None:
            for _ in range(3):
                try:
                    with transaction.atomic():
                        appliance = bindings.create_locked(new_key(p.app_id, p.local_id), install, p.type, p.name,
                                                           by=by, local_id=p.local_id, identity=p.identity)
                    break
                except bindings.KeyTaken:
                    continue
            else:
                raise ConnectError("key_taken")
            ApplianceProposal.objects.filter(pk=p.pk).delete()
            if audit:
                AuditEntry.record(p.app_id, "appliance_bind", True, f"{appliance.key}: {audit}")
            return appliance
        # A known appliance (a rollback-era row, or one whose connector was reinstalled): bound again and
        # marked connected. Only the very appliance this app found: its (app, local id) never moves.
        appliance = existing
        if appliance.remove_requested_at is not None:
            raise ConnectError("gone")
        if (appliance.source_app, appliance.local_id) != (p.app_id, p.local_id):
            raise ConnectError("other_connector")
        if appliance.type != p.type:
            raise ConnectError("type_changed")
        now = timezone.now()
        current = Binding.objects.select_for_update().filter(appliance=appliance, until__isnull=True).first()
        if current is not None and current.install_id != install.pk:
            raise ConnectError("other_connector")
        if current is None:
            bindings._quiet(appliance, now)
            bindings._new_binding(appliance, install, Binding.ADMIN, by, now)
            if audit:
                AuditEntry.record(p.app_id, "appliance_bind", True, f"{appliance.key}: {audit}")
        Appliance.objects.filter(pk=appliance.pk).update(approved_at=now)
        epoch.ensure(appliance.pk)
        epoch.bump(appliance.pk)
        ApplianceProposal.objects.filter(pk=p.pk).delete()
    appliance.refresh_from_db()
    rules.evaluate(appliance)
    return appliance


def _on_account(install, p, account_check):
    """Whether the proposal ``p`` is on the account list ``account_check`` still vouches for (the caller
    holds ``install``'s row lock)."""
    from hub_settings.account import install_cred_rev

    serial, machines, machines_rev = account_check
    return (bool(machines_rev) and machines_rev == install_cred_rev(install) and serial == p.local_id
            and serial in tuple(machines or ()))


def listen_off(install_pk, appliance_pk, expected_gen, by):
    """Settings → <app>'s Listen Off (#592, plan §0.5.10 item 1): end the appliance's binding to
    ``install_pk`` and propose it again, in one step, only while its active binding is still
    ``expected_gen`` (the one the page showed). Readings, events and history stay; the next On is
    :func:`connect` on that proposal (the same appliance, a new binding).

    Locks as :func:`bindings.bind`: the app's lease, the appliance's strict history fence (held through
    commit), ``rules._lock``, then install → appliance → binding → proposal. Everything the proposal
    holds comes from the locked install and appliance. Returns the proposal; raises
    :class:`ConnectError` (``stale``: nothing changed; ``busy``: the fence couldn't be taken) or
    ``leases.Busy``."""
    from appliance_history.store import FenceUnavailable
    from broker import leases
    from broker.models import AppInstall

    from . import bindings, rules
    from .models import Appliance, ApplianceProposal, Binding

    app_id = AppInstall.objects.filter(pk=install_pk).values_list("app_id", flat=True).first()
    key = Appliance.objects.filter(pk=appliance_pk).values_list("key", flat=True).first()
    if app_id is None or key is None or not isinstance(expected_gen, int):
        raise ConnectError("stale")
    try:
        with leases.held(app_id, "bind"), bindings.history_fence([key], strict=True), rules._lock, \
                transaction.atomic():
            install = AppInstall.objects.select_for_update().filter(pk=install_pk, app_id=app_id).first()
            appliance = Appliance.objects.select_for_update().filter(pk=appliance_pk, key=key).first()
            if install is None or appliance is None:
                raise ConnectError("stale")
            b = Binding.objects.select_for_update().filter(appliance=appliance, until__isnull=True).first()
            if (b is None or b.pk != expected_gen or b.install_id != install.pk or not appliance.local_id
                    or appliance.source_app != install.app_id or appliance.remove_requested_at is not None):
                raise ConnectError("stale")
            p = (ApplianceProposal.objects.select_for_update()
                 .filter(app_id=install.app_id, local_id=appliance.local_id).first())
            now = timezone.now()
            who = getattr(by, "get_username", lambda: "")()
            bindings._end_locked(appliance, "listen_off", now, detail=f" by {who}" if who else "")
            fields = {"install_id": install.pk, "publisher": install.publisher or "", "type": appliance.type,
                      "contract": bindings.contract_for(install, appliance.type), "name": appliance.name,
                      "identity": dict(appliance.identity or {}), "appliance_id": appliance.pk, "updated": now}
            if p is None:
                p = ApplianceProposal.objects.create(app_id=install.app_id, local_id=appliance.local_id,
                                                     created=now, **fields)
            else:
                for k, v in fields.items():
                    setattr(p, k, v)
                p.save()
            rules.evaluate(appliance, now)
    except FenceUnavailable:
        raise ConnectError("busy") from None
    return p


def ignore(proposal_pk):
    """An admin's Ignore: off the Found list, and the connector's register of it is refused from now on.
    The proposal row stays (hidden), so Connect from the Ignored list needs no new report."""
    from .models import ApplianceProposal, IgnoredProposal

    with transaction.atomic():
        p = ApplianceProposal.objects.select_for_update().filter(pk=proposal_pk).first()
        if p is None:
            return None
        IgnoredProposal.objects.get_or_create(app_id=p.app_id, local_id=p.local_id,
                                              defaults={"ignored_at": timezone.now(), "name": p.name})
    return p


def unignore(ignored_pk):
    """Stop ignoring: the connector may propose it again. Returns the (app id, local id), or None."""
    from .models import IgnoredProposal

    row = IgnoredProposal.objects.filter(pk=ignored_pk).first()
    if row is None:
        return None
    row.delete()
    return row.app_id, row.local_id


def found():
    """Settings → Connectors: open proposals (not ignored) of installs that still exist."""
    from broker.models import AppInstall

    from .models import ApplianceProposal, IgnoredProposal

    ignored = IgnoredProposal.objects.filter(app_id=OuterRef("app_id"), local_id=OuterRef("local_id"))
    live = AppInstall.objects.filter(pk=OuterRef("install_id"), app_id=OuterRef("app_id"))
    return list(ApplianceProposal.objects.exclude(Exists(ignored)).filter(Exists(live)))


def ignored():
    """The Ignored list: each row with its proposal when the app still proposes it (Connect), else None."""
    from .models import ApplianceProposal, IgnoredProposal

    rows = list(IgnoredProposal.objects.order_by("app_id", "name", "local_id"))
    props = {(p.app_id, p.local_id): p for p in ApplianceProposal.objects.filter(
        local_id__in=[r.local_id for r in rows])}
    return [(r, props.get((r.app_id, r.local_id))) for r in rows]


def unapproved():
    """Appliances bound but not connected by an admin (one an older image added during a rollback):
    fenced until an admin connects them (:func:`approve_existing`)."""
    from .models import Appliance

    return list(Appliance.objects.filter(approved_at__isnull=True, remove_requested_at__isnull=True)
                .order_by("name", "key"))


def approve_existing(appliance_pk, by):
    """An admin's Connect for an appliance that is bound but not connected (fail closed after a
    rollback): it is read and commanded again from now on."""
    from broker.models import AuditEntry

    from .control import epoch
    from .models import Appliance

    with transaction.atomic():
        a = Appliance.objects.select_for_update().filter(pk=appliance_pk, approved_at__isnull=True).first()
        if a is None:
            return False
        Appliance.objects.filter(pk=a.pk).update(approved_at=timezone.now())
        epoch.ensure(a.pk)
        AuditEntry.record("hub", "appliance_bind", True,
                          f"{a.key}: connected by {getattr(by, 'get_username', lambda: 'an admin')()}"[:300])
    from . import rules

    rules.evaluate(a)  # its rules run again from now on (skipped while it wasn't connected)
    return True


def forget_install(install):
    """An uninstall: the install's proposals go (its ignored list stays, for a reinstall)."""
    from .models import ApplianceProposal

    return ApplianceProposal.objects.filter(install_id=install.pk).delete()[0]
