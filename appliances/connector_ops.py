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
    if extends is not None and (extends != contract or not registry.allowed(extends, type_id)):
        return _refused("unknown_type")
    app_id, now = install.app_id, timezone.now()
    if IgnoredProposal.objects.filter(app_id=app_id, local_id=local_id).exists():
        return _refused("ignored")
    with transaction.atomic():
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
        if contracts.is_extension_id(b.contract) and registry.allowed(b.contract, a.type):
            ref["extends"] = b.contract
        if a.local_id:
            ref["local_id"] = a.local_id
        out.append(ref)
    return {"appliances": out}


# -- describe ----------------------------------------------------------------------------------------

def describe(install, grants, payload):
    from . import registry
    from .models import Appliance

    rpc = _rpc()
    _connector(install, check_image=False)  # rpc._appliance captures the ticket (the image asked once)
    appliance, _ticket = rpc._appliance(install, grants, payload)
    contract = registry.get(appliance)
    if contract is None:
        raise rpc.invalid(f"{appliance.key}: its contract isn't known")
    try:
        descriptor = contracts.check_descriptor(contract, payload.get("descriptor"))
    except ValueError as exc:
        raise rpc.invalid(str(exc)) from None
    if descriptor != appliance.descriptor:
        Appliance.objects.filter(pk=appliance.pk).update(descriptor=descriptor)
    return {"accepted": True}


# -- preflight -----------------------------------------------------------------------------------------

def _gen(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def preflight(install, grants, payload):
    """S15.4 then the S4 permit. ``{"ok": true}`` or ``{"ok": false, "reason"}``; the order is fixed:
    an unknown attempt, a caller that isn't the bound connector, a changed authority, an attempt that
    isn't the command's newest one sending, a passed send-by, then the permit taken already."""
    from . import apply, bindings
    from .control import epoch
    from .control.common import ACCEPTED, EXECUTE, SENDING
    from .models import Appliance, CommandAttempt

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
    with transaction.atomic():
        # The one lock order (control.epoch): the appliance, its epoch row FOR SHARE, then its binding.
        locked = Appliance.objects.select_for_update().filter(pk=head.command.appliance_id).first()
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
        newest = CommandAttempt.objects.filter(command_id=cmd.pk).order_by("-n").values_list("pk", flat=True).first()
        if (newest != attempt.pk or attempt.outcome != SENDING or attempt.transport != EXECUTE
                or cmd.state != ACCEPTED or attempt.binding_id != now_gen):
            return no("stale_attempt")
        now = timezone.now()
        if now >= min(attempt.send_by, cmd.send_by):
            return no("deadline")
        from .models import Command

        if not Command.objects.filter(pk=cmd.pk, permit_attempt__isnull=True).update(
                permit_attempt=attempt.pk, permitted_at=now):
            return no("already_permitted")
        CommandAttempt.objects.filter(pk=attempt.pk).update(preflight_at=now)
    return {"ok": True}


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


def connect(proposal_pk, by, name=None):
    """An admin's Connect: the proposal becomes an appliance bound to its install (or the appliance it
    names is bound again and marked connected), named ``name`` (the admin's; the connector's name when
    None). Connecting an ignored one stops ignoring it. Returns the appliance. Raises :class:`ConnectError`."""
    from broker.models import AppInstall

    from . import bindings
    from .control import epoch
    from .models import Appliance, ApplianceProposal, Binding, IgnoredProposal

    p = ApplianceProposal.objects.filter(pk=proposal_pk).first()
    if p is None:
        raise ConnectError("gone")
    if name is not None:
        name = name.strip()
        if not name or len(name) > ap.MAX_TITLE:
            raise ConnectError("bad_name")
        p.name = name
    install = AppInstall.objects.filter(pk=p.install_id, app_id=p.app_id).first()
    if install is None or not bindings.serves(install, p.type):
        raise ConnectError("not_a_connector")
    IgnoredProposal.objects.filter(app_id=p.app_id, local_id=p.local_id).delete()
    existing = Appliance.objects.filter(pk=p.appliance_id).first() if p.appliance_id else None
    if existing is None:
        for _ in range(3):
            try:
                appliance = bindings.create_appliance(new_key(p.app_id, p.local_id), install, p.type, p.name,
                                                      by=by, local_id=p.local_id, identity=p.identity)
                break
            except bindings.KeyTaken:
                continue
        else:
            raise ConnectError("key_taken")
        ApplianceProposal.objects.filter(pk=p.pk).delete()
        return appliance
    # A known appliance (a rollback-era row, or one whose connector was reinstalled): bind it again and
    # mark it connected, in one transaction under the app's lease.
    from broker import leases

    from . import rules

    with leases.held(install.app_id, "add"), rules._lock, transaction.atomic():
        install = AppInstall.objects.select_for_update().filter(pk=install.pk).first()
        appliance = Appliance.objects.select_for_update().filter(pk=existing.pk).first()
        if install is None or appliance is None or appliance.remove_requested_at is not None:
            raise ConnectError("gone")
        if appliance.type != p.type:
            raise ConnectError("type_changed")
        now = timezone.now()
        current = Binding.objects.select_for_update().filter(appliance=appliance, until__isnull=True).first()
        if current is not None and current.install_id != install.pk:
            raise ConnectError("other_connector")
        if current is None:
            bindings._quiet(appliance, now)
            bindings._new_binding(appliance, install, Binding.ADMIN, by, now)
        Appliance.objects.filter(pk=appliance.pk).update(approved_at=now, source_app=p.app_id, local_id=p.local_id)
        epoch.ensure(appliance.pk)
        epoch.bump(appliance.pk)
        ApplianceProposal.objects.filter(pk=p.pk).delete()
    appliance.refresh_from_db()
    return appliance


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
    return True


def forget_install(install):
    """An uninstall: the install's proposals go (its ignored list stays, for a reinstall)."""
    from .models import ApplianceProposal

    return ApplianceProposal.objects.filter(install_id=install.pk).delete()[0]
