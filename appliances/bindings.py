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


class Ticket(tuple):
    """``(appliance pk, binding pk, install pk, mapping version)``: who work in flight was started for.
    Compares equal to the plain tuple."""

    __slots__ = ()

    def __new__(cls, appliance, binding, install, version):
        return super().__new__(cls, (appliance, binding, install, int(version or 0)))

    appliance = property(lambda self: self[0])
    binding = property(lambda self: self[1])
    install = property(lambda self: self[2])
    version = property(lambda self: self[3])


def _tickets():
    """Active bindings of appliances not being removed, each with its mapping version, as one query."""
    from django.db.models import IntegerField, Subquery, Value
    from django.db.models.functions import Coalesce

    version = Mapping.objects.filter(appliance=OuterRef("appliance_id")).values("version")[:1]
    return (Binding.objects.filter(until__isnull=True, appliance__remove_requested_at__isnull=True)
            .annotate(v=Coalesce(Subquery(version, output_field=IntegerField()), Value(0)))
            .values_list("appliance_id", "pk", "install_id", "v"))


def ticket(appliance):
    """``appliance``'s :class:`Ticket` now, read in one query (binding, install and mapping version
    from one snapshot). With no connector (or while being removed) the binding and install are None."""
    pk = getattr(appliance, "pk", appliance)
    row = _tickets().filter(appliance_id=pk).first()
    return Ticket(*row) if row else Ticket(pk, None, None, 0)


def capture(install, key):
    """The ticket for appliance ``key`` if ``install`` is its connector now (one snapshot), else None:
    what a broker write from ``install`` is fenced by."""
    row = _tickets().filter(install_id=getattr(install, "pk", install), appliance__key=key).first()
    return Ticket(*row) if row else None


def still(ticket_):
    """Whether work holding ``ticket_`` may still write: the same binding, install and mapping version
    are current, in one snapshot."""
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
    """Whether ``install`` may read an appliance of ``type_id``: an enabled connector (its manifest says
    so) with a verified manifest listing the type, running an admitted image."""
    if install is None or not install.enabled or not verified(install):
        return False
    if (install.manifest or {}).get("kind") != "connector" or type_id not in types(install):
        return False
    return admitted(install)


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

def pinned_spec(install, fetch=None, raw=False):
    """``install``'s mapping spec (a dict; the SDK object with ``raw``) and the image it came from: asked
    of an admitted image, and only if the same admitted image (and install attempt) is there before and
    after the call. Raises ``connector.ConnectorError``."""
    from broker.models import AppInstall

    from . import connector

    def where():
        return AppInstall.objects.filter(pk=install.pk).values_list("manifest_image", "install_attempt").first()

    before = where()
    if before is None or not admitted(install):
        raise connector.ConnectorError(f"{install.app_id}: not admitted")
    spec = (fetch or connector.mapping)(install)
    if where() != before or not admitted(install):
        raise connector.ConnectorError(f"{install.app_id}: changed while it was asked")
    if raw:
        return spec, before[0] or ""
    return (spec.to_dict() if hasattr(spec, "to_dict") else dict(spec)), before[0] or ""


def mapping_stamp(appliance, spec=None):
    """What the mapping form was opened against: the connector (binding, install attempt and image),
    the connector's spec as fetched for the page, and the approved mapping version. Saving against a
    different one is refused (UX spec E3)."""
    b = active(appliance)
    version = Mapping.objects.filter(appliance=appliance).values_list("version", flat=True).first() or 0
    if b is None:
        return f"none:{version}"
    attempt = b.install.install_attempt if b.install is not None else ""
    image = (b.install.manifest_image or "") if b.install is not None else ""
    digest = spec_digest(spec) if spec is not None else ""
    raw = f"{b.pk}:{attempt}:{image}:{digest}:{version}"
    return f"{b.pk}:{version}:" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def preview_token(appliance, install, new_spec):
    """What the review page showed: changes when the appliance's binding, the target's install attempt,
    image or publisher, the mapping or the connector's spec change."""
    binding = Binding.objects.filter(appliance=appliance, until__isnull=True).values_list("pk", flat=True).first()
    version = Mapping.objects.filter(appliance=appliance).values_list("version", flat=True).first() or 0
    parts = [appliance.pk, binding or 0, install.pk, str(install.install_attempt), install.manifest_image or "",
             trusted_publisher(install), version, spec_digest(new_spec)]
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


def uninstall_snapshot(install):
    """What the uninstall form lists, from one query: ``(rows, token)``; ``rows`` are
    ``(appliance pk, key, name)`` in name order, and ``token`` covers the install's identity and the
    exact (appliance, binding) pairs. Empty list or not, the token is bound to the install."""
    rows = list(Binding.objects.filter(install_id=install.pk, until__isnull=True)
                .order_by("appliance__name", "appliance__key")
                .values_list("appliance_id", "appliance__key", "appliance__name", "pk"))
    pairs = sorted([a, b] for a, _k, _n, b in rows)
    parts = [install.pk, str(install.install_attempt), pairs]
    token = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    return [(a, k, n) for a, k, n, _b in rows], token


def uninstall_token(install):
    """:func:`uninstall_snapshot`'s token alone."""
    return uninstall_snapshot(install)[1]


# -- creating and ending --------------------------------------------------------------------------------

def check_key(key):
    """Refuse a key any appliance row has (with or without a connector). Keys are the hub's: a
    connector never chooses one (``appliances.register`` is a later milestone)."""
    if Appliance.objects.filter(key=key).exists():
        raise KeyTaken("Another appliance has this id.")


def create_appliance(key, install, type_id, name, by=None):
    """A new appliance read by ``install``, in one transaction under the app's lease (an uninstall of
    it can't run meanwhile). Raises :class:`KeyTaken`, :class:`BindError` or ``leases.Busy``."""
    from broker import leases
    from broker.models import AppInstall

    from . import rules

    with leases.held(install.app_id, "add"):
        with rules._lock, transaction.atomic():
            install = AppInstall.objects.select_for_update().filter(pk=install.pk).first()
            if install is None:
                raise BindError("gone_install")
            check_key(key)
            appliance = Appliance.objects.create(key=key, type=type_id, name=name, legacy_install=install)
            _new_binding(appliance, install, Binding.ADDED, by, timezone.now())
    return appliance


def _new_binding(appliance, install, approval, by, now, spec=None, image=None):
    b = Binding.objects.create(
        appliance=appliance, install=install, app_id=install.app_id, publisher=trusted_publisher(install),
        image=(install.manifest_image or "") if image is None else image, contract=appliance.type,
        sources=_sources(appliance),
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


def bind(appliance_key, app_id, *, by, token, approval=Binding.ADMIN, fetch=None, spec=None):
    """Connect the appliance with ``appliance_key`` to installed connector ``app_id`` (an admin on the
    review page). ``token`` is :func:`preview_token` as the page showed it.

    Under the target's lease (and the lease of the connector reading it now, if another one), the
    connector's mapping spec is asked of its admitted image (:func:`pinned_spec`; ``fetch`` replaces
    ``connector.mapping`` in tests), then, in one transaction, everything the token covers is
    checked again, including that the same image is still there. Ends the current connector first.
    Raises :class:`BindError` (nothing changed), ``connector.ConnectorError`` (it didn't answer;
    nothing changed) or :class:`broker.leases.Busy`."""
    from contextlib import ExitStack

    from broker import leases
    from broker.models import AppInstall, AuditEntry

    from . import rules, worker

    if spec is not None and fetch is None:
        fetch = lambda _install, _s=spec: _s  # noqa: E731 - tests: what the connector answers
    with ExitStack() as stack:
        stack.enter_context(leases.held(app_id, "bind"))
        now_app = (Binding.objects.filter(appliance__key=appliance_key, until__isnull=True)
                   .values_list("app_id", flat=True).first())
        if now_app and now_app != app_id:
            stack.enter_context(leases.held(now_app, "bind"))
        target = AppInstall.objects.filter(app_id=app_id).first()
        if target is None:
            raise BindError("gone_install")
        spec, image = pinned_spec(target, fetch)
        with rules._lock, transaction.atomic():
            current_install = (Binding.objects.filter(appliance__key=appliance_key, until__isnull=True)
                               .values_list("install_id", flat=True).first())
            ids = sorted({target.pk} | ({current_install} if current_install else set()))
            locked = {i.pk: i for i in AppInstall.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
            install = locked.get(target.pk)
            appliance = Appliance.objects.select_for_update().filter(key=appliance_key).first()
            if appliance is None:
                raise BindError("gone_appliance")
            if install is None or install.app_id != app_id:
                raise BindError("gone_install")
            if appliance.remove_requested_at is not None:
                raise BindError("removing")
            if not serves(install, appliance.type):
                raise BindError("not_a_connector")
            if (install.manifest_image or "") != image:
                raise BindError("stale")
            if not token or token != preview_token(appliance, install, spec):
                raise BindError("stale")
            now = timezone.now()
            current = Binding.objects.select_for_update().filter(appliance=appliance, until__isnull=True).first()
            if current is not None and current.install_id not in locked:
                raise BindError("stale")  # it moved meanwhile: its install isn't locked
            mapping = Mapping.objects.select_for_update().filter(appliance=appliance).first()
            review = review_mapping(mapping, spec)
            if current is not None:
                if current.install_id == install.pk:
                    raise BindError("stale")
                _end_locked(appliance, Binding.REBIND, now, detail=f" (to {install.app_id})")
            else:
                _quiet(appliance, now)
            b = _new_binding(appliance, install, approval, by, now, spec=spec, image=image)
            if mapping is not None and not review["kept"] and mapping.approved_at is not None:
                Mapping.objects.filter(pk=mapping.pk).update(approved_at=None)
            rules.evaluate(appliance, now)
            AuditEntry.record(install.app_id, "appliance_bind", True,
                              f"{appliance.key}: {approval}{' by ' + by.get_username() if getattr(by, 'pk', None) else ''}"
                              f"{'' if review['kept'] else ' (mapping needs review)'}"[:300])
            transaction.on_commit(worker.nudge)
    return b, review


def reconnect_after_install(install, fetch=None):
    """Connect again the appliances a previous install of the same app (and the same verified
    publisher) read until it was uninstalled. Holds the app's lease (the caller's when it has it).

    The new install's mapping spec is asked of its admitted image first (:func:`pinned_spec`): where the
    approved mapping isn't kept as it is under it (``review_mapping``), the appliance is connected but
    its mapping waits for an admin's review (not read until approved), like a connect on the review
    page. Idempotent; returns the appliances connected (none when the connector didn't answer: the
    worker's housekeeping tries again)."""
    from broker import leases
    from broker.models import AppInstall, AuditEntry

    from . import connector, rules, worker

    with leases.held(install.app_id, "reconnect"):
        fresh = AppInstall.objects.filter(pk=install.pk).first()
        if fresh is None or not fresh.enabled or not trusted_publisher(fresh) or not verified(fresh):
            return []
        if not _reconnectable(fresh):
            return []
        try:
            spec, image = pinned_spec(fresh, fetch)
        except connector.ConnectorError as exc:
            log.info("%s: not reconnected yet: %s", fresh.app_id, exc)
            return []
        with rules._lock, transaction.atomic():
            install = AppInstall.objects.select_for_update().filter(pk=install.pk).first()
            if install is None or not install.enabled or (install.manifest_image or "") != image:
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
                mapping = Mapping.objects.select_for_update().filter(appliance=appliance).first()
                review = review_mapping(mapping, spec)
                _quiet(appliance, now)
                _new_binding(appliance, install, Binding.REINSTALL, None, now, spec=spec, image=image)
                if mapping is not None and not review["kept"] and mapping.approved_at is not None:
                    Mapping.objects.filter(pk=mapping.pk).update(approved_at=None)
                rules.evaluate(appliance, now)
                AuditEntry.record(install.app_id, "appliance_bind", True,
                                  f"{appliance.key}: reinstall{'' if review['kept'] else ' (mapping needs review)'}")
                done.append(appliance)
            if done:
                transaction.on_commit(worker.nudge)
    return done


def _reconnectable(install):
    """Whether any appliance waits for ``install`` to connect it again (cheap: skips the spec call)."""
    return Binding.objects.filter(app_id=install.app_id, ended=Binding.UNINSTALL, until__lt=install.created,
                                  appliance__remove_requested_at__isnull=True).exclude(
        appliance__in=Binding.objects.filter(until__isnull=True).values("appliance_id")).exists()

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
#
# ``AppInstall.admitted_image``/``publisher`` are the admission of the image the app RUNS: the catalog
# read that listed that very image, and its publisher. An update stages what it asks for in
# ``pending_image``/``pending_publisher``; it is admitted only once a manifest has been verified against
# the running image and that image is the staged one (:func:`admit_running`). A failed or ambiguous
# update (the supervisor kept the old build, or the hub can't tell which build runs) never moves the
# admission: the old one stays as long as the old image runs. Any other image (a supervisor rebuild
# after its own catalog poll) is looked up in the catalog by digest before it is admitted. Until it
# is, nothing of the app is admitted: no decode, mapping call or report (:func:`admitted`).


def _publisher_changed(old, new):
    """A change ends the app's bindings: a known publisher replaced by another one, or by one the
    catalog read can't name. Unknown before (installed before the hub kept it) is not a change."""
    return bool(old) and old != (new or "")


def admitted(install):
    """Whether the hub may talk to ``install`` for appliances now: not a container, or its live image
    is the one its manifest was verified against (``remote.dispatchable``) and that image is the
    admitted one. Reads the install row fresh."""
    from broker import remote
    from broker.models import AppInstall
    from broker.services import _same_build

    if install is None:
        return False
    row = AppInstall.objects.filter(pk=install.pk).first()
    if row is None or not row.enabled:
        return False
    if not row.is_container:
        return True
    return _same_build(row.manifest_image, row.admitted_image) and remote.dispatchable(row)


def stage_image(record, entry):
    """Before an update asks for catalog ``entry``'s image (an update, a rebuild): stage it, and when
    its publisher differs from the admitted one, end the app's bindings first, committed, so no old
    binding vouches for the replacement. Returns the appliances that lost their connector."""
    from broker import catalog, leases
    from broker.models import AppInstall

    from . import rules

    new = catalog.publisher_of(entry)
    image = (entry or {}).get("image") or ""
    with leases.fence(), rules._lock:
        row = AppInstall.objects.select_for_update().get(pk=record.pk)
        old = row.publisher or ""
        ended = []
        if _publisher_changed(old, new):
            ended = unbind_all(row, Binding.PUBLISHER_CHANGED)
        row.pending_publisher, row.pending_image = new or "", image
        row.save(update_fields=["pending_publisher", "pending_image", "updated"])
    record.pending_publisher, record.pending_image = row.pending_publisher, row.pending_image
    if ended:
        log.warning("%s: an update changes its publisher (%r -> %r); %d appliance(s) have no connector",
                    record.app_id, old, new, len(ended))
    return ended


HELD = "held"


def admit_running(install):
    """After a manifest was verified against the running image (committed): admit that image.

    The admitted image already: nothing. The staged one: admitted with its staged publisher. Any other
    image: looked up in the catalog by digest; admitted with the listing's publisher, :data:`HELD`
    (not admitted, tried again by the worker's housekeeping) when the catalog can't be read or doesn't
    list it. A publisher change ends the bindings first. Returns "admitted", "unchanged" or
    :data:`HELD`. Raises ``leases.Busy`` when another operation holds the app (it admits itself)."""
    from broker import catalog, leases
    from broker.models import AppInstall, AuditEntry
    from broker.services import _same_build

    from . import rules

    with leases.held(install.app_id, "admit"):
        row = AppInstall.objects.filter(pk=install.pk).first()
        if row is None or not row.is_container or not row.manifest_image:
            return "unchanged"
        image = row.manifest_image
        if _same_build(image, row.admitted_image):
            return "unchanged"
        if row.pending_image and _same_build(image, row.pending_image):
            new = row.pending_publisher
        else:
            try:
                listed = catalog.by_image(row.app_id, image)
            except catalog.CatalogError as exc:
                log.warning("%s: running image not admitted yet (catalog: %s)", row.app_id, exc)
                return HELD
            if listed is None:
                log.warning("%s: running image %s isn't in the catalog; not admitted", row.app_id, image)
                AuditEntry.record(row.app_id, "apps.admit", False, f"{image[-19:]}: not in the catalog")
                return HELD
            new = listed.publisher
        with leases.fence(), rules._lock:
            locked = AppInstall.objects.select_for_update().get(pk=row.pk)
            if not _same_build(locked.manifest_image, image):
                return HELD  # another fetch replaced it meanwhile; that one admits
            old = locked.publisher or ""
            ended = unbind_all(locked, Binding.PUBLISHER_CHANGED) if _publisher_changed(old, new) else []
            locked.publisher, locked.admitted_image = new or "", image
            if _same_build(locked.pending_image, image):
                locked.pending_publisher, locked.pending_image = "", ""
            locked.save(update_fields=["publisher", "admitted_image", "pending_publisher", "pending_image",
                                       "updated"])
            AuditEntry.record(row.app_id, "apps.admit", True,
                              f"{image[-19:]} from {new or 'an unknown publisher'}"
                              f"{f'; {len(ended)} appliance(s) have no connector' if ended else ''}"[:300])
    install.publisher, install.admitted_image = locked.publisher, locked.admitted_image
    return "admitted"


def admit_due():
    """The worker's retry of :func:`admit_running` for container installs running an image that isn't
    admitted (the catalog couldn't be read, or an image swapped under the hub). Never raises."""
    from broker import leases
    from broker.models import AppInstall
    from broker.services import _same_build

    out = []
    for row in AppInstall.objects.filter(runtime=AppInstall.CONTAINER).exclude(manifest_image__isnull=True) \
            .exclude(manifest_image=""):
        if _same_build(row.manifest_image, row.admitted_image):
            continue
        try:
            if admit_running(row) == "admitted":
                out.append(row.app_id)
        except leases.Busy:
            continue
        except Exception:  # noqa: BLE001 - housekeeping
            log.exception("appliances: admitting %s failed", row.app_id)
    return out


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


__all__ = ["ACTIVE", "BindError", "KeyTaken", "Stale", "Ticket", "active", "active_for", "admit_due", "admit_running",
           "admitted", "bind", "bound_to", "candidates", "capture", "check", "check_key", "connector_of",
           "create_appliance", "end", "mapping_stamp", "pinned_spec", "reconcile", "reconnect_after_install",
           "reconnect_due", "stage_image", "still", "ticket", "trusted_publisher", "unbind_all", "uninstall_snapshot",
           "uninstall_token", "PENDING", "CANCELLED"]
