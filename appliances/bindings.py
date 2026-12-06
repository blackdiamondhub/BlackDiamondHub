"""Which connector reads each appliance: bindings (docs/apps-and-connectors-design.md §12.2).

An appliance is read by at most one connector install at a time: its active :class:`~.models.Binding`
(``until`` null). Uninstalling the connector ends it, and the appliance has **no connector**: it keeps
its readings, mapping and history, shows "No connector" and never alerts. A reinstall of the same
catalog app from the same verified publisher connects it again by itself; anything else needs an admin
on the review page (``views.connect_page``).

This is the only module that reads or writes ``Appliance.legacy_install`` (the old ``install_id``
column, kept as a shadow of the active binding for one stable release so the previous image still
runs on this schema); ``appliances/tests/test_bindings_guard.py`` enforces that.

Lock order, everywhere (a test records it): the app lease → ``rules._lock`` → the transaction →
``AppInstall`` → appliances (pk order) → ``Binding`` → ``Mapping`` → ``Incident`` → ``Delivery``.

In-flight work (a worker reading, a broker report, a heartbeat, a backfill) carries a **ticket**,
``(appliance pk, binding pk, mapping version)``, taken when it starts and checked again under the
appliance row lock where it writes (:func:`ticket`): nothing done for an old binding lands after the
binding changed.
"""
import hashlib
import json
import logging

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .models import CANCELLED, LIVE_STATES, PENDING, RESOLVED, ActiveSignal, Appliance, Binding, Incident, Mapping

log = logging.getLogger(__name__)

NO_CONNECTOR = "No connector."
UNBOUND_EVIDENCE = "unbound"


def active_for(field="pk"):
    """``Exists`` for "the appliance at ``field`` has an active binding" (``"pk"`` on Appliance,
    ``"appliance"``/``"appliance_id"`` on its related models)."""
    return Exists(Binding.objects.filter(appliance=OuterRef(field), until__isnull=True))


ACTIVE = active_for("pk")


class BindError(Exception):
    """Refused; the message is for the admin. Nothing changed."""


class KeyTaken(BindError):
    pass


class Stale(Exception):
    """The ticket of work in flight no longer matches: its binding or mapping changed."""


# -- reading ------------------------------------------------------------------------------------------

def active(appliance):
    """``appliance``'s active binding (with its install), or None."""
    pk = getattr(appliance, "pk", appliance)
    return Binding.objects.filter(appliance_id=pk, until__isnull=True).select_related("install").first()


def connector_of(appliance):
    """The install reading ``appliance`` now, or None (no connector)."""
    b = active(appliance)
    return b.install if b is not None else None


def bound_to(install):
    """Appliances ``install`` reads now."""
    return Appliance.objects.filter(bindings__install=install, bindings__until__isnull=True).order_by("pk")


def ticket(appliance):
    """``(appliance pk, active binding pk or None, mapping version or 0)``."""
    pk = getattr(appliance, "pk", appliance)
    binding = Binding.objects.filter(appliance_id=pk, until__isnull=True).values_list("pk", flat=True).first()
    version = Mapping.objects.filter(appliance_id=pk).values_list("version", flat=True).first() or 0
    return (pk, binding, version)


def still(ticket_):
    """Whether work holding ``ticket_`` may still write (its binding is the active one)."""
    return ticket_ is not None and ticket_[1] is not None and ticket(ticket_[0]) == tuple(ticket_)


def history(appliance):
    """Every binding of ``appliance``, newest first."""
    return list(Binding.objects.filter(appliance=appliance).select_related("install", "approved_by")
                .order_by("-since", "-pk"))


def last(appliance):
    """The newest binding, active or not."""
    return Binding.objects.filter(appliance=appliance).order_by("-since", "-pk").first()


# -- connectors ---------------------------------------------------------------------------------------

def types(install):
    """The appliance types ``install``'s (stored) manifest lists."""
    return [t for t in (getattr(install, "manifest", None) or {}).get("appliance_types") or () if isinstance(t, str)]


def verified(install):
    """Whether ``install``'s manifest is verified: for a container, fetched from the image it runs."""
    if install is None or install.manifest is None:
        return False
    return bool(install.manifest_image) if install.is_container else True


def trusted_publisher(install):
    """``install``'s publisher when the hub can vouch for it, else "": recorded at admission from the
    catalog, and the manifest verified against the very image that admission named."""
    from broker.services import _same_build

    if install is None or not install.publisher or not install.is_container:
        return ""
    if not install.manifest_image or not install.admitted_image:
        return ""
    return install.publisher if _same_build(install.manifest_image, install.admitted_image) else ""


def serves(install, type_id):
    return install is not None and install.enabled and verified(install) and type_id in types(install)


def candidates(appliance):
    """Installed, enabled connectors with a verified manifest that read ``appliance``'s type, except the
    one reading it now."""
    from broker.models import AppInstall

    current = Binding.objects.filter(appliance=appliance, until__isnull=True).values_list("install_id", flat=True).first()
    out = [i for i in AppInstall.objects.filter(enabled=True).order_by("app_id")
           if i.pk != current and serves(i, appliance.type)]
    return out


# -- the mapping spec ---------------------------------------------------------------------------------

def canonical_spec(spec):
    """The parts of a connector's ``MappingSpec`` that decide how readings are read, canonical: per
    role its domain, match and required, and every role's freshness. None when ``spec`` is empty or
    malformed."""
    from bdh_sdk import appliances as ap

    if not spec:
        return None
    try:
        s = spec if isinstance(spec, ap.MappingSpec) else ap.MappingSpec.from_dict(spec)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return {
        "integration": s.integration,
        "roles": {rid: {"domain": r.domain, "match": r.match, "required": bool(r.required)}
                  for rid, r in sorted(s.roles.items())},
        "freshness": {rid: s.freshness_for(rid) for rid in sorted(s.roles)},
    }


def spec_digest(spec):
    canon = canonical_spec(spec)
    if canon is None:
        return ""
    return hashlib.sha256(json.dumps(canon, sort_keys=True).encode()).hexdigest()


def review_mapping(mapping, new_spec):
    """How the approved ``mapping`` fares with a connector whose spec is ``new_spec``.

    ``{"kept": bool, "unmapped": [role labels], "unused": [role labels], "changed": [role labels]}``:
    kept when nothing that decides how readings are read changed for a mapped role, no newly required
    role is unmapped and freshness is the same."""
    old = canonical_spec(getattr(mapping, "spec", None) or {}) if mapping is not None else None
    new = canonical_spec(new_spec)
    mapped = set((getattr(mapping, "roles", None) or {}) if mapping is not None else ())
    out = {"kept": True, "unmapped": [], "unused": [], "changed": [], "unmapped_ids": []}
    if new is None:
        out["kept"] = False
        return out
    from .rules import role_label

    def label(rid):
        return role_label(rid).capitalize()

    if old is None or mapping is None or not mapping.approved:
        out["kept"] = False
    old_roles = (old or {}).get("roles", {})
    for rid, r in new["roles"].items():
        if r["required"] and rid not in mapped:
            out["unmapped"].append(label(rid))
            out["unmapped_ids"].append(rid)
            out["kept"] = False
        elif rid in mapped and old_roles.get(rid) != r:
            out["changed"].append(label(rid))
            out["kept"] = False
    for rid in old_roles:
        if rid not in new["roles"]:
            out["unused"].append(label(rid))
            if rid in mapped:
                out["kept"] = False
    if old is not None:
        before, after = old.get("freshness") or {}, new["freshness"]
        if any(before.get(rid) != after.get(rid) for rid in mapped if rid in after):
            out["kept"] = False
        if old.get("integration") != new.get("integration"):
            out["kept"] = False
    return out


def role_labels(spec, ids):
    """Role ids spelled out the way the rest of the appliance pages do (``rules.role_label``)."""
    from .rules import role_label

    return [role_label(i).capitalize() for i in ids]


# -- the freshness token of the review page --------------------------------------------------------------

def preview_token(appliance, install, new_spec):
    """What the review page showed: changes when the appliance's binding, the target's install attempt,
    image or publisher, the mapping or the connector's spec change."""
    binding = Binding.objects.filter(appliance=appliance, until__isnull=True).values_list("pk", flat=True).first()
    version = Mapping.objects.filter(appliance=appliance).values_list("version", flat=True).first() or 0
    parts = [appliance.pk, binding or 0, install.pk, str(install.install_attempt), install.manifest_image or "",
             trusted_publisher(install), version, spec_digest(new_spec)]
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


def uninstall_token(install):
    """What the uninstall form listed: the install's identity and the appliances it reads now."""
    pairs = sorted(Binding.objects.filter(install=install, until__isnull=True)
                   .values_list("appliance__key", "pk"))
    parts = [install.pk, str(install.install_attempt), [list(p) for p in pairs]]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


# -- creating and ending --------------------------------------------------------------------------------

def check_key(key):
    """Refuse a key any appliance row has (with or without a connector). Keys are the hub's: a
    connector never chooses one (``appliances.register`` is a later milestone)."""
    if Appliance.objects.filter(key=key).exists():
        raise KeyTaken("Another appliance has this id.")


def create_appliance(key, install, type_id, name, by=None):
    """A new appliance read by ``install``, in one transaction."""
    from broker.models import AppInstall

    with transaction.atomic():
        install = AppInstall.objects.select_for_update().get(pk=install.pk)
        check_key(key)
        appliance = Appliance.objects.create(key=key, type=type_id, name=name, legacy_install=install)
        _new_binding(appliance, install, Binding.ADDED, by, timezone.now())
    return appliance


def _new_binding(appliance, install, approval, by, now, spec=None):
    b = Binding.objects.create(
        appliance=appliance, install=install, app_id=install.app_id, publisher=trusted_publisher(install),
        image=install.manifest_image or "", contract=appliance.type, sources=_sources(appliance),
        spec_digest=spec_digest(spec) if spec is not None else _mapping_digest(appliance),
        since=now, approval=approval, approved_by=by if getattr(by, "pk", None) else None)
    Appliance.objects.filter(pk=appliance.pk).update(legacy_install=install)
    return b


def _mapping_digest(appliance):
    spec = Mapping.objects.filter(appliance=appliance).values_list("spec", flat=True).first()
    return spec_digest(spec) if spec else ""


def _sources(appliance):
    m = Mapping.objects.filter(appliance=appliance).first()
    return sources_of(m)


def sources_of(mapping):
    """Where the hub reads the appliance from (for the binding record and the review page)."""
    if mapping is None or not mapping.approved:
        return {"primary": "connector", "fallback": None, "commands": None}
    if (mapping.esphome_host or "").strip():
        return {"primary": "esphome", "fallback": "ha" if mapping.ha_device else None, "commands": None}
    return {"primary": "ha", "fallback": None, "commands": None}


def _quiet(appliance, now):
    """What the connector asserted and the freshness the source worker kept go; so do the live
    incidents (resolved) and their unsent pushes. Readings, events, identity, mapping and history stay."""
    from . import outbox, rules

    ActiveSignal.objects.filter(appliance=appliance).delete()
    Mapping.objects.filter(appliance=appliance).update(source="", alive_at=None, source_down_since=None,
                                                         role_seen={}, last_error="")
    for inc in Incident.objects.select_for_update().filter(appliance=appliance, state__in=LIVE_STATES):
        inc.state, inc.resolved_at = RESOLVED, now
        rules._evidence(inc, now, UNBOUND_EVIDENCE, "No connector")
        inc.save(update_fields=["state", "resolved_at", "evidence"])
        outbox.cancel_pending(inc)
    rules._settle_parents(now)


def _end_locked(appliance, reason, now, detail=""):
    """End ``appliance``'s active binding; the caller holds ``rules._lock`` and a transaction, and
    ``appliance`` is locked. Returns the ended binding or None."""
    from broker.models import AuditEntry

    from . import worker

    b = Binding.objects.select_for_update().filter(appliance=appliance, until__isnull=True).first()
    if b is None:
        return None
    b.until, b.ended = max(now, b.since), reason
    b.save(update_fields=["until", "ended"])
    Appliance.objects.filter(pk=appliance.pk).update(legacy_install=None)
    _quiet(appliance, now)
    AuditEntry.record(b.app_id, "appliance_unbind", True, f"{appliance.key}: {reason}{detail}"[:300])
    transaction.on_commit(worker.nudge)
    return b


def end(appliance, reason, now=None):
    """End ``appliance``'s connector (no connector from now on). Returns the ended binding or None."""
    from . import rules

    now = now or timezone.now()
    with rules._lock, transaction.atomic():
        appliance = Appliance.objects.select_for_update().get(pk=appliance.pk)
        b = _end_locked(appliance, reason, now)
        if b is not None:
            rules.evaluate(appliance, now)
    return b


def release(install):
    """Before ``install``'s row is deleted: clear the shadow column wherever it still names it (every
    binding of it has ended by then). Returns how many rows changed."""
    return Appliance.objects.filter(legacy_install=install).update(legacy_install=None)


def unbind_all(install, reason, now=None):
    """End every binding of ``install`` (it is being uninstalled, or an update changed its publisher).
    Returns the appliances, pk order. The caller holds the app's lease."""
    from broker.models import AppInstall

    from . import rules

    now = now or timezone.now()
    with rules._lock, transaction.atomic():
        AppInstall.objects.select_for_update().filter(pk=install.pk).exists()
        out = []
        for appliance in Appliance.objects.select_for_update().filter(
                pk__in=list(bound_to(install).values_list("pk", flat=True))).order_by("pk"):
            if _end_locked(appliance, reason, now) is not None:
                rules.evaluate(appliance, now)
                out.append(appliance)
    return out


def bind(appliance_key, app_id, *, by, token, spec, approval=Binding.ADMIN):
    """Connect the appliance with ``appliance_key`` to installed connector ``app_id`` (an admin on the
    review page). ``token`` is :func:`preview_token` as the page showed it, ``spec`` the connector's
    mapping spec as fetched for this request. Ends the current connector first. Raises
    :class:`BindError` (nothing changed) or :class:`broker.leases.Busy`."""
    from broker import leases
    from broker.models import AppInstall, AuditEntry

    from . import rules, worker

    with leases.held(app_id, "bind"):
        with rules._lock, transaction.atomic():
            install = AppInstall.objects.select_for_update().filter(app_id=app_id).first()
            appliance = Appliance.objects.select_for_update().filter(key=appliance_key).first()
            if appliance is None:
                raise BindError("gone_appliance")
            if install is None:
                raise BindError("gone_install")
            if appliance.remove_requested_at is not None:
                raise BindError("removing")
            if not serves(install, appliance.type):
                raise BindError("not_a_connector")
            if not token or token != preview_token(appliance, install, spec):
                raise BindError("stale")
            now = timezone.now()
            current = Binding.objects.select_for_update().filter(appliance=appliance, until__isnull=True).first()
            mapping = Mapping.objects.select_for_update().filter(appliance=appliance).first()
            review = review_mapping(mapping, spec)
            if current is not None:
                if current.install_id == install.pk:
                    raise BindError("stale")
                _end_locked(appliance, Binding.REBIND, now, detail=f" (to {install.app_id})")
            else:
                _quiet(appliance, now)
            b = _new_binding(appliance, install, approval, by, now, spec=spec)
            if mapping is not None and not review["kept"] and mapping.approved_at is not None:
                Mapping.objects.filter(pk=mapping.pk).update(approved_at=None)
            rules.evaluate(appliance, now)
            AuditEntry.record(install.app_id, "appliance_bind", True,
                              f"{appliance.key}: {approval}{' by ' + by.get_username() if getattr(by, 'pk', None) else ''}"
                              f"{'' if review['kept'] else ' (mapping needs review)'}"[:300])
            transaction.on_commit(worker.nudge)
    return b, review


def reconnect_after_install(install):
    """Connect again the appliances a previous install of the same app (and the same verified
    publisher) read until it was uninstalled. Holds the app's lease (the caller's when it has it).
    Idempotent; returns the appliances connected."""
    from broker import leases
    from broker.models import AppInstall, AuditEntry

    from . import rules, worker

    with leases.held(install.app_id, "reconnect"):
        with rules._lock, transaction.atomic():
            install = AppInstall.objects.select_for_update().filter(pk=install.pk).first()
            if install is None or not install.enabled:
                return []
            publisher = trusted_publisher(install)
            if not publisher or not verified(install):
                return []
            listed = set(types(install))
            ids = list(Binding.objects.filter(app_id=install.app_id, ended=Binding.UNINSTALL,
                                              until__lt=install.created).values_list("appliance_id", flat=True))
            done = []
            now = timezone.now()
            for appliance in Appliance.objects.select_for_update().filter(pk__in=ids).order_by("pk"):
                latest = Binding.objects.select_for_update().filter(appliance=appliance).order_by("-since", "-pk").first()
                if latest is None or latest.until is None or latest.ended != Binding.UNINSTALL:
                    continue
                if latest.app_id != install.app_id or not latest.until < install.created:
                    continue
                if not latest.publisher or latest.publisher != publisher:
                    continue
                if appliance.type not in listed or appliance.remove_requested_at is not None:
                    continue
                _quiet(appliance, now)
                _new_binding(appliance, install, Binding.REINSTALL, None, now)
                rules.evaluate(appliance, now)
                AuditEntry.record(install.app_id, "appliance_bind", True, f"{appliance.key}: reinstall")
                done.append(appliance)
            if done:
                transaction.on_commit(worker.nudge)
    return done


def reconnect_due():
    """The retry of :func:`reconnect_after_install` for installs whose manifest was verified later.
    Skips an app that is busy; never raises."""
    from broker import leases
    from broker.models import AppInstall

    app_ids = set(Binding.objects.filter(ended=Binding.UNINSTALL).exclude(publisher="")
                  .values_list("app_id", flat=True))
    out = []
    for install in AppInstall.objects.filter(app_id__in=app_ids, enabled=True):
        if not trusted_publisher(install):
            continue
        waiting = [a for a in Appliance.objects.filter(~ACTIVE, bindings__app_id=install.app_id,
                                                       remove_requested_at__isnull=True).distinct()
                   if (l := last(a)) is not None and l.ended == Binding.UNINSTALL and l.until < install.created]
        if not waiting:
            continue
        try:
            out += reconnect_after_install(install)
        except leases.Busy:
            continue
        except Exception:  # noqa: BLE001 - housekeeping
            log.exception("appliances: reconnecting %s failed", install.app_id)
    return out


# -- provenance on updates ------------------------------------------------------------------------------

def admit_image(record, entry):
    """Before an update replaces ``record``'s image with catalog ``entry``'s: record the publisher that
    admitted it. A different publisher (or one the catalog read can't name) ends the app's bindings
    first; unknown before (installed before the hub kept it) is not a change. Commits on its own, so
    no old binding outlives the check. Returns the appliances that lost their connector."""
    from broker import catalog, leases
    from broker.models import AppInstall

    from . import rules

    new = catalog.publisher_of(entry)
    image = (entry or {}).get("image") or ""
    # Lock order (plan §18.4): the lease and its fence, then rules._lock, then rows.
    with leases.fence(), rules._lock:
        row = AppInstall.objects.select_for_update().get(pk=record.pk)
        old = row.publisher or ""
        ended = []
        if not new or (old and old != new):
            ended = unbind_all(row, Binding.PUBLISHER_CHANGED)
        row.publisher, row.admitted_image = new or "", image
        row.save(update_fields=["publisher", "admitted_image", "updated"])
    record.publisher, record.admitted_image = row.publisher, row.admitted_image
    if ended:
        log.warning("%s: an update changed its publisher (%r -> %r); %d appliance(s) have no connector",
                    record.app_id, old, new, len(ended))
    return ended


# -- repair and checks ----------------------------------------------------------------------------------

def publisher_lost(install):
    """Appliances that have had no connector since an update changed ``install``'s publisher (for the
    Manage page's note), name order."""
    out = []
    for a in Appliance.objects.filter(~ACTIVE, bindings__app_id=install.app_id,
                                      bindings__ended=Binding.PUBLISHER_CHANGED,
                                      remove_requested_at__isnull=True).distinct().order_by("name", "key"):
        latest = last(a)
        if latest is not None and latest.app_id == install.app_id and latest.ended == Binding.PUBLISHER_CHANGED:
            out.append(a)
    return out

def reconcile():
    """Make the shadow column agree with the bindings; give an appliance written by the previous image
    (a shadow and no binding rows at all) its binding. Never ends a binding or brings an ended one
    back, and reads no catalog. Returns a list of what it did."""
    from broker.models import AppInstall

    did = []
    with transaction.atomic():
        for a in Appliance.objects.select_for_update().order_by("pk"):
            b = Binding.objects.filter(appliance=a, until__isnull=True).first()
            if b is None and a.legacy_install_id is not None:
                if not Binding.objects.filter(appliance=a).exists():
                    install = AppInstall.objects.filter(pk=a.legacy_install_id).first()
                    if install is not None:
                        m = Mapping.objects.filter(appliance=a).first()
                        Binding.objects.create(
                            appliance=a, install=install, app_id=install.app_id, publisher="", image="",
                            contract=a.type, sources=sources_of(m), spec_digest="",
                            since=a.created, approval=Binding.BACKFILL,
                            approved_by=m.approved_by if m is not None else None)
                        did.append(f"{a.key}: connected to {install.app_id} (written by the previous version)")
                        log.warning("appliances: %s", did[-1])
                        continue
                Appliance.objects.filter(pk=a.pk).update(legacy_install=None)
                did.append(f"{a.key}: cleared a stale connector column")
                log.warning("appliances: %s", did[-1])
            elif b is not None and a.legacy_install_id != b.install_id:
                Appliance.objects.filter(pk=a.pk).update(legacy_install=b.install_id)
                did.append(f"{a.key}: connector column set from its connector")
                log.warning("appliances: %s", did[-1])
    return did


def check():
    """What stops a rollback to the previous image: a list of problems, empty when there are none."""
    from .models import SENDING, Delivery

    problems = []
    for a in Appliance.objects.order_by("key"):
        b = Binding.objects.filter(appliance=a, until__isnull=True).first()
        if b is None:
            problems.append(f"{a.key}: no connector")
        elif a.legacy_install_id != b.install_id:
            problems.append(f"{a.key}: connector column {a.legacy_install_id} != connector {b.install_id}")
        if a.remove_requested_at is not None:
            problems.append(f"{a.key}: removal pending")
    n = Delivery.objects.filter(status=SENDING).count()
    if n:
        problems.append(f"{n} push(es) being sent; wait two minutes and check again")
    return problems


__all__ = ["ACTIVE", "BindError", "KeyTaken", "Stale", "active", "active_for", "bind", "bound_to", "candidates",
           "check", "check_key", "connector_of", "create_appliance", "end", "reconcile", "reconnect_after_install",
           "reconnect_due", "ticket", "trusted_publisher", "unbind_all", "uninstall_token", "PENDING", "CANCELLED"]
