"""Who may command what (plan §4, §5.4): the checks run at accept, at the claim and in the final check.

Every check reads the database fresh, so the claim and the final check (under the appliance's lock)
see any revocation that committed before them. :func:`failures` lists every reason that fails;
:func:`first` picks the one a command reports, by the fixed order below (plan §5.4.5).
"""
from django.conf import settings
from django.utils import timezone

from ..models import Binding, ControlApproval, ControlOverride, Mapping
from . import epoch, gate
from .common import ADMIN, EXECUTE, GUEST, INHUB, command_roles, spec_digest

#: When several checks fail at one step, the command's reason is the first of these that failed.
ORDER = (
    "authority_changed", "bad_ticket", "not_granted", "not_shared", "guest_not_allowed", "needs_screen",
    "control_not_approved", "writes_disabled", "local_override", "connector_changed", "no_connector",
        "not_bound", "not_admitted", "source_unavailable", "not_ready", "invalid_translation", "deadline", "cap_reached",
    "handoff_timeout",
)
_RANK = {r: i for i, r in enumerate(ORDER)}


def first(reasons):
    """The reason to report from ``reasons`` (None if empty). Reasons outside :data:`ORDER` come after."""
    reasons = [r for r in reasons if r]
    if not reasons:
        return None
    return min(reasons, key=lambda r: (_RANK.get(r, len(ORDER)), r))


def live_approval(appliance_pk):
    return ControlApproval.objects.filter(appliance_id=appliance_pk, revoked_at__isnull=True).first()


def effective_authority(appliance):
    """``(contract, authority digest)`` of ``appliance``'s effective contract now (M5 H2 §2.2): the admitted
    registration (base plus its approved extension), never the base fallback: ``(None, "")`` when it can't
    be resolved, which approves nothing."""
    from .common import authority_digest
    from .execute_path import effective_contract

    contract = effective_contract(appliance)
    return contract, (authority_digest(contract) if contract is not None else "")


def approval_state(appliance_pk, binding_pk=None, mapping=None, transport=None):
    """``"none"``, ``"renew"`` (approved, but the binding, mapping, spec or authority changed since) or
    ``"ok"``. ``transport`` (default: derived, :func:`~.common.transport_for`): an in-hub approval never
    satisfies an execute appliance, nor the reverse."""
    from .common import transport_for

    a = live_approval(appliance_pk)
    if a is None:
        last = ControlApproval.objects.filter(appliance_id=appliance_pk).order_by("-approved_at").first()
        return "renew" if last is not None and last.revoked_by_id is None else "none"
    if binding_pk is None:
        binding_pk = (Binding.objects.filter(appliance_id=appliance_pk, until__isnull=True)
                      .values_list("pk", flat=True).first())
    if transport is None:
        transport = transport_for(appliance_pk)
    if transport == EXECUTE:
        return "ok" if execute_approval_ok(a, appliance_pk, binding_pk) else "renew"
    if mapping is None:
        mapping = Mapping.objects.filter(appliance_id=appliance_pk).first()
    if mapping is None or binding_pk is None or a.transport != INHUB:
        return "renew"
    ok = (a.binding_id == binding_pk and a.mapping_version == mapping.version
          and a.spec_digest == spec_digest(mapping.spec) and a.roles == command_roles(mapping.spec))
    return "ok" if ok else "renew"


def execute_approval_ok(a, appliance_pk, binding_pk, control=None, authority=None):
    """Whether live approval ``a`` allows execute control of the appliance now: an execute approval for
    the current binding whose digest is the effective contract's authority digest (and ``authority``,
    the command's, when given), covering ``control`` when given, with the appliance connected by an
    admin (M5 H2 §2.1)."""
    from ..models import Appliance

    if a is None or a.transport != EXECUTE or a.revoked_at is not None or binding_pk is None:
        return False
    if a.binding_id != binding_pk:
        return False
    row = Appliance.objects.filter(pk=appliance_pk).first()
    if row is None or row.approved_at is None:
        return False
    _contract, digest = effective_authority(row)
    if not digest or a.spec_digest != digest:
        return False
    if authority is not None and a.spec_digest != authority:
        return False
    return control is None or control in (a.controls or ())


def admitted_build(install):
    """Whether ``install`` is a connector the hub may command through: a container whose verified manifest
    came from the very build admitted for it. Any publisher."""
    from ..bindings import admitted_build as _admitted

    return _admitted(install)


def first_party(install):
    """Whether ``install`` comes from the verified first-party publisher: only the information-only
    third-party marker on the permission rows reads it; it gates nothing."""
    from ..bindings import trusted_publisher

    return bool(install) and trusted_publisher(install) in tuple(getattr(settings, "FIRST_PARTY_PUBLISHERS", ()))


class NotApprovable(ValueError):
    pass


def approve(appliance_pk, user, now=None):
    """An admin allows control through the appliance's current connector, mapping and spec (plan §7.4).
    A live approval it replaces is revoked in the same transaction, with the epoch bumped (the new one
    may allow fewer roles). Raises :class:`NotApprovable` without an approved mapping and a connector."""
    from django.db import transaction

    from .pipeline import _lock_appliance

    now = now or timezone.now()
    with transaction.atomic():
        if _lock_appliance(appliance_pk) is None:
            raise NotApprovable("no such appliance")
        binding = Binding.objects.filter(appliance_id=appliance_pk, until__isnull=True).first()
        if binding is None or binding.install_id is None:
            raise NotApprovable("it has no connector")
        from .common import transport_for

        transport = transport_for(appliance_pk)
        if transport == EXECUTE:
            return _approve_execute(appliance_pk, binding, user, now)
        if transport != INHUB:
            raise NotApprovable("the hub can't control it")
        mapping = Mapping.objects.filter(appliance_id=appliance_pk).first()
        if mapping is None or not mapping.approved_at:
            raise NotApprovable("its mapping isn't approved")
        roles = command_roles(mapping.spec)
        if not roles:
            raise NotApprovable("its connector maps nothing it can command")
        epoch.ensure(appliance_pk)  # one made by an older image (a rollback) has no epoch row yet
        if live_approval(appliance_pk) is not None:
            epoch.bump(appliance_pk)  # the appliance, then its epoch row, then the approval (lock order)
            ControlApproval.objects.filter(appliance_id=appliance_pk, revoked_at__isnull=True).update(
                revoked_at=now, revoked_by_id=getattr(user, "pk", None))
        return ControlApproval.objects.create(
            appliance_id=appliance_pk, binding_id=binding.pk, mapping_version=mapping.version,
            spec_digest=spec_digest(mapping.spec), roles=roles, approved_by_id=getattr(user, "pk", None),
            approved_at=now, transport=INHUB)


def _approve_execute(appliance_pk, binding, user, now):
    """M5 H2 §2.2: "Allow control" of a connector appliance. Its authority is the admitted contract
    (no mapping, no write gate): the approval names the binding, the effective contract's authority
    digest and its controls. Needs the appliance connected by an admin and the connector's build
    admitted. Under the appliance's lock (the caller's transaction)."""
    from broker.models import AppInstall

    from ..models import Appliance
    from .common import control_names

    row = Appliance.objects.filter(pk=appliance_pk).first()
    if row is None or row.approved_at is None:
        raise NotApprovable("it isn't connected yet")
    install = AppInstall.objects.filter(pk=binding.install_id).first()
    if install is None or not install.enabled or not admitted_build(install):
        raise NotApprovable("its connector's build isn't approved")
    contract, digest = effective_authority(row)
    names = control_names(contract)
    if not names:
        raise NotApprovable("its connector has nothing it can control")
    epoch.ensure(appliance_pk)
    if live_approval(appliance_pk) is not None:
        epoch.bump(appliance_pk)
        ControlApproval.objects.filter(appliance_id=appliance_pk, revoked_at__isnull=True).update(
            revoked_at=now, revoked_by_id=getattr(user, "pk", None))
    return ControlApproval.objects.create(
        appliance_id=appliance_pk, binding_id=binding.pk, mapping_version=0, spec_digest=digest, roles=[],
        approved_by_id=getattr(user, "pk", None), approved_at=now, transport=EXECUTE, controls=names)


def revoke(appliance_pk, user, now=None):
    """An admin stops control (plan §7.4). Bumps the epoch in the same transaction (S15.1), so a command
    accepted before it is refused ``authority_changed``, or, if its final check already holds the epoch
    row, was written before the revocation. Returns whether there was anything to revoke."""
    from django.db import transaction

    from .pipeline import _lock_appliance

    now = now or timezone.now()
    with transaction.atomic():
        if _lock_appliance(appliance_pk) is None or live_approval(appliance_pk) is None:
            return False
        epoch.bump(appliance_pk)
        ControlApproval.objects.filter(appliance_id=appliance_pk, revoked_at__isnull=True).update(
            revoked_at=now, revoked_by_id=getattr(user, "pk", None))
        return True


def live_override(appliance_pk, control):
    return ControlOverride.objects.filter(appliance_id=appliance_pk, control=control, cleared_at__isnull=True).first()


def keep(appliance_pk, control, override_id, reported, user, now=None):
    """"Keep <value>" on the override banner (§7.5): the change made at the device stands.

    The banner names one override (``override_id``) and the value it showed (``reported``). Under the
    appliance's lock this changes nothing unless that override is still live for ``control`` and still
    shows that value: a banner left on another screen can't end a newer command's intent. Then it clears
    the override and ends the intents it was raised against (those started before it). Returns whether
    it did."""
    from django.db import transaction

    from ..models import Intent
    from .pipeline import _lock_appliance

    now = now or timezone.now()
    with transaction.atomic():
        if _lock_appliance(appliance_pk) is None:
            return False
        o = ControlOverride.objects.filter(pk=override_id, appliance_id=appliance_pk, control=control,
                                           cleared_at__isnull=True).first()
        if o is None or o.value_reported != reported:
            return False
        # Lock order: the appliance, then intents, then the override.
        Intent.objects.filter(appliance_id=appliance_pk, control=control, ended_at__isnull=True,
                              start__lte=o.since).update(ended_at=now, ended_how="kept")
        ControlOverride.objects.filter(pk=o.pk).update(cleared_at=now, cleared_by_id=getattr(user, "pk", None),
                                                       cleared_how=ControlOverride.KEEP)
        return True


def covered_by_principal(cmd):
    """Whether :class:`~.consumer.FinalPrincipal` re-checks ``cmd``'s caller under row locks (an app's
    command, via "page", or an S14 redemption, via "screen" with an install). Everything else (a direct
    hub-screen submit, voice) keeps the user re-check in :func:`failures` (M5 H2 §3.2)."""
    if cmd.install_id is None:
        return False
    return cmd.via == "page" or (cmd.via == "screen" and cmd.confirmation_id is not None)


def failures(cmd, ctl, *, transport=None, role=None, captured=True, now=None):
    """Every reason ``cmd`` (a :class:`~appliances.models.Command`, saved or not) may not be sent now.

    ``captured``: compare the command's ``binding_gen``/``auth_epoch`` with the current ones (taking
    the epoch row ``FOR SHARE``; callers are in a transaction under the appliance's lock). ``role``:
    the mapping role a translation writes to, checked against the approval. ``transport``: the
    transport sending it (default: the command's own)."""
    from broker.models import AppInstall

    from . import quiesce
    from .common import transport_for

    now = now or timezone.now()
    transport = transport or cmd.transport or INHUB
    out = []
    if captured and epoch.share(cmd.appliance_id) != (cmd.binding_gen, cmd.auth_epoch):
        out.append("authority_changed")
    if cmd.user_id is not None and not covered_by_principal(cmd):
        # An app's command (via "page") and an S14 redemption re-check their whole principal instead,
        # under row locks (consumer.FinalPrincipal: authority_changed).
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.filter(pk=cmd.user_id, is_active=True).first()
        if user is None or (cmd.principal_class == ADMIN and not user.is_staff):
            out.append("bad_ticket")
    if ctl is None:
        return out + ["unknown_control"]
    if cmd.principal_class == GUEST and not ctl.guest:
        out.append("guest_not_allowed")
    if ctl.confirm == "screen" and cmd.confirmation_id is None:
        out.append("needs_screen")
    binding = Binding.objects.filter(appliance_id=cmd.appliance_id, until__isnull=True).first()
    mapping = Mapping.objects.filter(appliance_id=cmd.appliance_id).first()
    if binding is None or binding.install_id is None:
        out.append("no_connector")
    else:
        if transport == EXECUTE:
            # The server-side transport rule, the same one accept used: a command can't change transport.
            if transport_for(cmd.appliance_id) != EXECUTE or cmd.transport != EXECUTE:
                out.append("authority_changed")  # §1: stored and derived transports disagree
            if binding.pk != cmd.binding_id:
                out.append("connector_changed")
        elif binding.pk != cmd.binding_id or (mapping is not None and mapping.version != cmd.mapping_version):
            out.append("connector_changed")
        install = AppInstall.objects.filter(pk=binding.install_id).first()
        # The target connector runs the build admitted for it (its publisher isn't checked: the admin's
        # control approval and the caller's grant are the gates, r2 ruling).
        # The connector fence, from rows (the supervisor is asked at dispatch, ``bindings.fence``): a
        # disabled connector can't execute. Authority itself (the contract, every cap) never depends on
        # this: a disabled connector's appliances keep their last admitted contract.
        if install is not None and not install.enabled:
            out.append("not_bound")
        if not admitted_build(install):
            out.append("not_admitted")
        if transport == EXECUTE:
            # M5 H2 §2.1: the admin's live execute approval for this binding, at this authority digest
            # (the effective contract's now and the command's), covering this control.
            if not execute_approval_ok(live_approval(cmd.appliance_id), cmd.appliance_id, binding.pk,
                                       control=cmd.control, authority=cmd.authority or ""):
                out.append("control_not_approved")
        elif approval_state(cmd.appliance_id, binding.pk, mapping, transport=INHUB) != "ok":
            out.append("control_not_approved")
        elif role is not None and role not in (live_approval(cmd.appliance_id).roles or ()):
            out.append("control_not_approved")
    if transport == INHUB:
        if not gate.is_open():
            out.append("writes_disabled")
        if mapping is None or not mapping.approved_at or not (mapping.esphome_host or "").strip():
            out.append("source_unavailable")
    elif quiesce.is_paused():
        out.append("writes_disabled")  # §11: the cause ("paused") is recorded on the command
    if cmd.principal_class != ADMIN and live_override(cmd.appliance_id, cmd.control) is not None:
        out.append("local_override")
    if cmd.send_by is not None and now >= cmd.send_by:
        out.append("deadline")
    return out


def guest_ok(caller_row, target_row, appliance, shares, views):
    """A guest-ticket command (plan §6, H4), decided only from rows the caller locked: the calling app is
    usable by guests now (``caller_row``, the locked guest list ``shares``, the supervisor's ``views``
    fetched before the transaction), and the target's bound connector (``target_row``) has the appliance-data
    opt-in (``access.connector_shared``) and the target's sensitivity is ``normal``. Fails closed."""
    from hub import guest_access

    from . import access

    if target_row is None or not target_row.get("enabled") or not access.connector_shared(target_row, shares):
        return False
    if not access.normal(appliance) or access.guest_control_forbidden(appliance):
        return False  # M8 ruling (a): a guest never commands a water heater, shared or not
    return guest_access.row_guest_can_use(caller_row, shares, views)
