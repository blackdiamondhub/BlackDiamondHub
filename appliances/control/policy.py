"""Who may command what (plan §4, §5.4): the checks run at accept, at the claim and in the final check.

Every check reads the database fresh, so the claim and the final check (under the appliance's lock)
see any revocation that committed before them. :func:`failures` lists every reason that fails;
:func:`first` picks the one a command reports, by the fixed order below (plan §5.4.5).
"""
from django.conf import settings
from django.utils import timezone

from ..models import Binding, ControlApproval, ControlOverride, Mapping
from . import epoch, gate
from .common import ADMIN, GUEST, INHUB, command_roles, spec_digest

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


def approval_state(appliance_pk, binding_pk=None, mapping=None):
    """``"none"``, ``"renew"`` (approved, but the binding, mapping or spec changed since) or ``"ok"``."""
    a = live_approval(appliance_pk)
    if a is None:
        last = ControlApproval.objects.filter(appliance_id=appliance_pk).order_by("-approved_at").first()
        return "renew" if last is not None and last.revoked_by_id is None else "none"
    if binding_pk is None:
        binding_pk = (Binding.objects.filter(appliance_id=appliance_pk, until__isnull=True)
                      .values_list("pk", flat=True).first())
    if mapping is None:
        mapping = Mapping.objects.filter(appliance_id=appliance_pk).first()
    if mapping is None or binding_pk is None:
        return "renew"
    ok = (a.binding_id == binding_pk and a.mapping_version == mapping.version
          and a.spec_digest == spec_digest(mapping.spec) and a.roles == command_roles(mapping.spec))
    return "ok" if ok else "renew"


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
        mapping = Mapping.objects.filter(appliance_id=appliance_pk).first()
        if binding is None or binding.install_id is None:
            raise NotApprovable("it has no connector")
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
            approved_at=now)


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


def failures(cmd, ctl, *, transport=INHUB, role=None, captured=True, now=None):
    """Every reason ``cmd`` (a :class:`~appliances.models.Command`, saved or not) may not be sent now.

    ``captured``: compare the command's ``binding_gen``/``auth_epoch`` with the current ones (taking
    the epoch row ``FOR SHARE``; callers are in a transaction under the appliance's lock). ``role``:
    the mapping role a translation writes to, checked against the approval."""
    from broker.models import AppInstall

    now = now or timezone.now()
    out = []
    if captured and epoch.share(cmd.appliance_id) != (cmd.binding_gen, cmd.auth_epoch):
        out.append("authority_changed")
    if cmd.user_id is not None and cmd.via != "page":
        # An app's command (via "page") re-checks its whole principal instead, under row locks
        # (consumer.FinalPrincipal: authority_changed).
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
        if binding.pk != cmd.binding_id or (mapping is not None and mapping.version != cmd.mapping_version):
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
        if approval_state(cmd.appliance_id, binding.pk, mapping) != "ok":
            out.append("control_not_approved")
        elif role is not None and role not in (live_approval(cmd.appliance_id).roles or ()):
            out.append("control_not_approved")
    if transport == INHUB:
        if not gate.is_open():
            out.append("writes_disabled")
        if mapping is None or not mapping.approved_at or not (mapping.esphome_host or "").strip():
            out.append("source_unavailable")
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
