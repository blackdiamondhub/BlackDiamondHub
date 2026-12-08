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
from collections import namedtuple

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
    """``(appliance pk, binding pk, install pk, mapping version, image)``: who work in flight was
    started for, including the admitted image of the connector (None when it has none now: no work
    may start). Compares equal to the plain tuple."""

    __slots__ = ()

    def __new__(cls, appliance, binding, install, version, image=None):
        return super().__new__(cls, (appliance, binding, install, int(version or 0), image))

    appliance = property(lambda self: self[0])
    binding = property(lambda self: self[1])
    install = property(lambda self: self[2])
    version = property(lambda self: self[3])
    image = property(lambda self: self[4])


def _ticket_image(runtime, enabled, manifest_image, admitted_image):
    """The image work for a binding is pinned to, from the install row alone: "" for an app the hub
    doesn't run in a container, its verified image when that is the admitted one, else None (held)."""
    from broker.models import AppInstall
    from broker.services import _same_build

    if runtime is None or not enabled:
        return None
    if runtime != AppInstall.CONTAINER:
        return ""
    if manifest_image and _same_build(manifest_image, admitted_image):
        return manifest_image
    return None


def _tickets(*extra):
    """Active bindings of appliances not being removed, each with its mapping version and the install's
    image fields, as one query; ``extra`` fields follow the ticket's eight (read in the same snapshot)."""
    from django.db.models import IntegerField, Subquery, Value
    from django.db.models.functions import Coalesce

    version = Mapping.objects.filter(appliance=OuterRef("appliance_id")).values("version")[:1]
    # Only appliances an admin connected (M5): one the previous image inserted (approved_at NULL) is
    # fenced like one with no connector until an admin connects it.
    return (Binding.objects.filter(until__isnull=True, appliance__remove_requested_at__isnull=True,
                                   appliance__approved_at__isnull=False)
            .annotate(v=Coalesce(Subquery(version, output_field=IntegerField()), Value(0)))
            .values_list("appliance_id", "pk", "install_id", "v", "install__runtime", "install__enabled",
                         "install__manifest_image", "install__admitted_image", *extra))


def _to_ticket(row):
    a, b, i, v, runtime, enabled, manifest_image, admitted_image = row[:8]
    return Ticket(a, b, i, v, _ticket_image(runtime, enabled, manifest_image, admitted_image) if i else None)


def ticket(appliance):
    """``appliance``'s :class:`Ticket` now, read in one query (binding, install, image and mapping
    version from one snapshot). With no connector (or while being removed) the binding and install
    are None."""
    pk = getattr(appliance, "pk", appliance)
    row = _tickets().filter(appliance_id=pk).first()
    return _to_ticket(row) if row else Ticket(pk, None, None, 0, None)


def capture(install, key):
    """The ticket for appliance ``key`` if ``install`` is its connector now and runs the image the
    ticket is pinned to (one snapshot, then the supervisor asked: :func:`admitted_now`), else None:
    what a broker write from ``install`` is fenced by."""
    row = _tickets().filter(install_id=getattr(install, "pk", install), appliance__key=key).first()
    if not row:
        return None
    t = _to_ticket(row)
    if t.image is None or admitted_now(t.install) != t.image:
        return None
    return t


def still(ticket_):
    """Whether work holding ``ticket_`` may still write: the same binding, install, mapping version and
    admitted image are current, in one snapshot (database only: callers run it under locks)."""
    return (ticket_ is not None and ticket_[1] is not None and len(ticket_) == 5 and ticket_[4] is not None
            and ticket(ticket_[0]) == tuple(ticket_))


def still_many(tickets_):
    """``{ticket: still(ticket)}`` for all of ``tickets_``, read in ONE query (one snapshot), so a caller
    bounded by a deadline pays one statement however many tickets it holds."""
    tickets_ = list(tickets_)
    shaped = [t for t in tickets_ if t is not None and len(t) == 5 and t[1] is not None and t[4] is not None]
    now = {}
    if shaped:
        for row in _tickets().filter(appliance_id__in=sorted({t[0] for t in shaped})):
            now[row[0]] = _to_ticket(row)
    return {t: (t in shaped and now.get(t[0]) == tuple(t)) for t in tickets_}


# -- who answered: the approved identity, fenced through commit ------------------------------------------
#
# A container connector's answer comes back through the supervisor with the identity of the container that
# gave it (its build and the fingerprint of the token it runs: ``connector.answered_by``). It is committed
# only if that is the identity approved for the connector, read under the binding's row lock, in the
# transaction that writes it. Every change of that identity (an admission, a manifest stored for another
# build, a token rotated or put back) locks the install row and then the app's active bindings
# (:func:`lock_identity`) before it writes, so it can't land between the check and the commit.


def identity_ok(row, served, need=False):
    """Whether every ``(image, token fingerprint)`` in ``served`` is the identity approved for install
    ``row`` now: its admitted, verified build and a token it may run. The caller holds a lock that fences
    identity changes (the install row, or an active binding of it). An app the hub doesn't run in a
    container has no such identity: nothing it answered came through the supervisor."""
    from broker.services import _same_build
    from broker.tokens import accepted_fingerprints

    image = _ticket_image(row.runtime, row.enabled, row.manifest_image, row.admitted_image)
    if image is None:
        return False
    if image == "":
        return not served
    if need and not served:
        return False  # an answer was committed with no record of who gave it
    fps = None
    for got in served:
        if not got or len(got) != 2 or not got[0] or not got[1] or not _same_build(got[0], image):
            return False
        if fps is None:
            # Only tokens minted for this very build (a token identifies one build: tokens.minted_for).
            fps = accepted_fingerprints(row, image)
        if got[1] not in fps:
            return False
    return True


def served_ok(binding_pk, served):
    """Lock active binding ``binding_pk`` and check :func:`identity_ok` for its install (read after the
    lock). False if the binding ended."""
    from broker.models import AppInstall

    install_id = (Binding.objects.select_for_update(of=("self",)).filter(pk=binding_pk, until__isnull=True)
                  .values_list("install_id", flat=True).first())
    if install_id is None:
        return False
    row = AppInstall.objects.filter(pk=install_id).first()
    return row is not None and identity_ok(row, served)


def auth_ok(binding_pk, auth, build=True):
    """Lock active binding ``binding_pk`` and check that ``auth``, the token a connector's own write (a
    report, an event, a signal) was signed with, is still one its install may run (read after the lock,
    which a token's retirement or rotation takes first: :func:`lock_identity`). False if the binding
    ended or the token was retired since: the write is refused and the connector sends it again."""
    from broker.tokens import still_current

    install_id = (Binding.objects.select_for_update(of=("self",)).filter(pk=binding_pk, until__isnull=True)
                  .values_list("install_id", flat=True).first())
    return install_id is not None and still_current(install_id, auth, build)


def lock_identity(install_pk, extra=()):
    """Before a change of install ``install_pk``'s approved identity (in a transaction): lock its row, then
    the appliances it reads, then their active bindings, each in pk order (the one lock order: install →
    appliance → binding), so no commit that checked the old identity under those locks (:func:`served_ok`,
    :func:`auth_ok`) is in flight, and a caller that goes on to end the bindings (:func:`unbind_all`) or
    touch the appliances already holds them in order. Holding the install row keeps new bindings to it
    out (:func:`bind` and :func:`create_appliance` lock it first). Returns the locked install row (None if
    it is gone).

    M3 PR2 (plan §2, H3): the install fence (``broker.fence``, exclusive) comes first, so no result push
    for the install is in flight while its identity changes. The appliances locked are its whole
    **commandable set** (its own bound appliances and the ones its ``appliances.control:`` grants cover),
    and their epochs are **bumped** before the bindings are locked: a command an app submitted under the
    old identity (a token rotated away, a reinstall, an uninstall) is refused ``authority_changed`` at its
    final check, even with its permissions unchanged. ``extra``: more appliance pks to lock and bump with
    them, in the same pk order (a writer that goes on to widen its grants: the new cover)."""
    from broker import fence
    from broker.models import AppInstall

    from .control import access, epoch

    fence.install(install_pk)
    row = AppInstall.objects.select_for_update().filter(pk=install_pk).first()
    pks = access.commandable(install_pk, access.perms(row) if row is not None else ()) | set(extra)
    locked = list(Appliance.objects.select_for_update(of=("self",)).filter(pk__in=pks)
                  .order_by("pk").values_list("pk", flat=True))
    epoch.bump(*locked)
    list(Binding.objects.select_for_update(of=("self",)).filter(install_id=install_pk, until__isnull=True)
         .order_by("pk").values_list("pk", flat=True))
    return row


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
    if install is None or not install.publisher:
        return ""
    return install.publisher if admitted_build(install) else ""


def admitted_build(install):
    """Whether ``install`` is a container whose manifest was verified against the very image admission
    named (whoever publishes it)."""
    from broker.services import _same_build

    if install is None or not install.is_container:
        return False
    if not install.manifest_image or not install.admitted_image:
        return False
    return bool(_same_build(install.manifest_image, install.admitted_image))


def serves(install, type_id):
    """Whether ``install`` may read an appliance of ``type_id``: an enabled connector (its manifest says
    so) with a verified manifest listing the type, running an admitted image."""
    if install is None or not install.enabled or not verified(install):
        return False
    from broker.remote import is_connector

    if not is_connector(install.manifest) or type_id not in types(install):
        return False
    return admitted(install)


def candidates(appliance):
    """Installed, enabled connectors with a verified manifest that read ``appliance``'s type, except the
    one reading it now. None for an appliance a connector found by itself (``local_id``): it can't be
    moved to another connector (:func:`bind` refuses ``registered``)."""
    from broker.models import AppInstall

    if appliance.local_id:
        return []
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

def _pinned(install, fetch=None, served=None):
    """``(spec object, image, install attempt)``: asked of an admitted image, and only if the same image
    and install attempt are there before and after the call. Who answered is added to ``served`` (a list,
    when given): the commit that uses the spec checks it (:func:`identity_ok`). Raises
    ``connector.ConnectorError``."""
    from broker.models import AppInstall

    from . import connector

    def where():
        return AppInstall.objects.filter(pk=install.pk).values_list("manifest_image", "install_attempt").first()

    before = where()
    if before is None or not admitted(install):
        raise connector.ConnectorError(f"{install.app_id}: not admitted")
    with connector.answered_by() as answered:
        spec = (fetch or connector.mapping)(install)
    if served is not None:
        served.extend(answered)
    if where() != before or not admitted(install):
        raise connector.ConnectorError(f"{install.app_id}: changed while it was asked")
    return spec, before[0] or "", str(before[1])


def pinned_spec(install, fetch=None, raw=False, served=None):
    """``install``'s mapping spec (a dict; the SDK object with ``raw``) and the image it came from (see
    :func:`_pinned`). Raises ``connector.ConnectorError``."""
    spec, image, _attempt = _pinned(install, fetch, served)
    if raw:
        return spec, image
    return (spec.to_dict() if hasattr(spec, "to_dict") else dict(spec)), image


Pin = namedtuple("Pin", "binding install attempt image")


def pinned_mapping_spec(appliance, fetch=None, served=None):
    """For the mapping page: ``(spec object, Pin)``, the spec of the connector reading ``appliance`` and
    exactly which connection it came from (binding, install, install attempt, image), the same binding
    before and after the call. The page's stamp is built from this pin, never from a fresh read, so a
    connector change between the fetch and the stamp makes the save stale. Raises
    ``connector.ConnectorError``."""
    from . import connector

    b = active(appliance)
    if b is None or b.install is None:
        raise connector.ConnectorError(f"{appliance.key}: no connector")
    spec, image, attempt = _pinned(b.install, fetch, served)
    now = Binding.objects.filter(appliance_id=appliance.pk, until__isnull=True).values_list("pk", "install_id").first()
    if now != (b.pk, b.install_id):
        raise connector.ConnectorError(f"{appliance.key}: its connector changed while it was asked")
    return spec, Pin(b.pk, b.install_id, attempt, image)


def current_pin(appliance):
    """The Pin of ``appliance``'s connection as it is now (call under the install, appliance and binding
    locks to compare with a page's), or None with no connector."""
    b = active(appliance)
    if b is None or b.install is None:
        return None
    return Pin(b.pk, b.install_id, str(b.install.install_attempt), b.install.manifest_image or "")


def mapping_stamp(appliance, spec=None, pin=None):
    """What the mapping form was opened against: the connector (binding, install attempt and image: the
    ``pin`` the spec came with, or the connection now), the connector's spec as fetched for the page, and
    the approved mapping version. Saving against a different one is refused (UX spec E3)."""
    version = Mapping.objects.filter(appliance=appliance).values_list("version", flat=True).first() or 0
    if pin is None:
        pin = current_pin(appliance)
    if pin is None:
        return f"none:{version}"
    digest = spec_digest(spec) if spec is not None else ""
    raw = f"{pin.binding}:{pin.attempt}:{pin.image}:{digest}:{version}"
    return f"{pin.binding}:{version}:" + hashlib.sha256(raw.encode()).hexdigest()[:32]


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


def create_appliance(key, install, type_id, name, by=None, *, local_id="", identity=None):
    """A new appliance read by ``install``, in one transaction under the app's lease (an uninstall of
    it can't run meanwhile). ``local_id``: the connector's own id for it, when it registered it
    (``appliances.register``; the admin's Connect). Raises :class:`KeyTaken`, :class:`BindError` or
    ``leases.Busy``."""
    from broker import leases
    from broker.models import AppInstall

    from . import rules

    with leases.held(install.app_id, "add"):
        # Checked again under the lease (an update or an uninstall of it can't run meanwhile): the form
        # was built from a page that may be old.
        fresh = AppInstall.objects.filter(pk=install.pk).first()
        if fresh is None:
            raise BindError("gone_install")
        if not serves(fresh, type_id):
            raise BindError("not_a_connector")
        with rules._lock, transaction.atomic():
            install = AppInstall.objects.select_for_update().filter(pk=install.pk).first()
            if install is None:
                raise BindError("gone_install")
            if (install.manifest_image, install.install_attempt, install.enabled) != (
                    fresh.manifest_image, fresh.install_attempt, fresh.enabled):
                raise BindError("not_a_connector")
            check_key(key)
            appliance = create_locked(key, install, type_id, name, by=by, local_id=local_id, identity=identity)
    return appliance


def create_locked(key, install, type_id, name, by=None, *, local_id="", identity=None):
    """The insert itself, for a caller that already holds the app's lease, ``rules._lock`` and the
    install's row lock inside a transaction and has checked ``serves`` there (``create_appliance``, the
    admin's Connect). Raises :class:`KeyTaken`."""
    from .control import epoch

    check_key(key)
    appliance = Appliance.objects.create(key=key, type=type_id, name=name, legacy_install=install,
                                         source_app=install.app_id if local_id else "",
                                         local_id=local_id or "", identity=dict(identity or {}),
                                         approved_at=timezone.now())
    _new_binding(appliance, install, Binding.ADDED, by, timezone.now())
    epoch.ensure(appliance.pk)  # its S15 epoch row, in the same transaction
    return appliance


def contract_for(install, type_id):
    """The contract an appliance of ``type_id`` is bound with under ``install``: the extension of that base
    its manifest lists (``petkit.feeder/1``), else the base type itself."""
    from bdh_sdk.appliance_contracts import is_extension_id

    for t in types(install):
        if t != type_id and is_extension_id(t):
            ext = next((e.get("contract") for e in (install.manifest or {}).get("extensions") or ()
                        if isinstance(e, dict) and isinstance(e.get("contract"), dict)
                        and e["contract"].get("id") == t), None)
            if ext is not None and ext.get("extends") == type_id:
                return t
    return type_id


def _new_binding(appliance, install, approval, by, now, spec=None, image=None):
    sources = _sources(appliance)
    if appliance.local_id:  # registered by its connector (M5): read and commanded through it
        sources = {"primary": "connector", "fallback": None, "commands": "connector"}
    b = Binding.objects.create(
        appliance=appliance, install=install, app_id=install.app_id, publisher=trusted_publisher(install),
        image=(install.manifest_image or "") if image is None else image,
        contract=contract_for(install, appliance.type), sources=sources,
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
    with history_fence([appliance.key]), rules._lock, transaction.atomic():
        appliance = Appliance.objects.select_for_update().get(pk=appliance.pk)
        b = _end_locked(appliance, reason, now)
        if b is not None:
            rules.evaluate(appliance, now)
    return b


def history_fence(keys, strict=False):
    """The exclusive history fence of ``keys`` (``appliance_history.store.exclusive``), held around a
    change of their connector or mapping: taken before ``rules._lock`` and released after the
    transaction commits. ``strict`` raises ``store.FenceUnavailable`` when it can't be taken."""
    from appliance_history import store

    return store.exclusive(keys, strict=strict)


def _bound_keys(install):
    return list(bound_to(install).values_list("key", flat=True))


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
    with history_fence(_bound_keys(install)), rules._lock, transaction.atomic():
        AppInstall.objects.select_for_update().filter(pk=install.pk).exists()
        out = []
        appliances = list(Appliance.objects.select_for_update().filter(
            pk__in=list(bound_to(install).values_list("pk", flat=True))).order_by("pk"))
        # Every binding before anything below it (mappings, incidents): install → appliance → binding.
        list(Binding.objects.select_for_update().filter(appliance__in=[a.pk for a in appliances],
                                                        until__isnull=True).order_by("pk").values_list("pk", flat=True))
        for appliance in appliances:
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
        if Appliance.objects.filter(key=appliance_key).exclude(local_id="").exists():
            raise BindError("registered")  # early, before asking the connector; again under the locks
        served = []
        spec, image = pinned_spec(target, fetch, served=served)
        # Strict: a connect starts reading under another connector and mapping, so no writer may race it;
        # when the fence can't be taken nothing changes (store.FenceUnavailable; the page says try again).
        stack.enter_context(history_fence([appliance_key], strict=True))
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
            if appliance.local_id:
                # Found by its connector: it stays with that app (its local id is that app's). Another
                # connector takes it over only by its own proposal and Connect, never by a move.
                raise BindError("registered")
            if not serves(install, appliance.type):
                raise BindError("not_a_connector")
            if (install.manifest_image or "") != image or not live(install, image):
                raise BindError("stale")
            # Who answered the spec is the identity approved for it, under the install row lock that every
            # change of that identity takes first.
            if not identity_ok(install, served, need=fetch is None):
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
    from broker.models import AppInstall

    from . import connector, rules

    with leases.held(install.app_id, "reconnect"):
        fresh = AppInstall.objects.filter(pk=install.pk).first()
        if fresh is None or not fresh.enabled or not trusted_publisher(fresh) or not verified(fresh):
            return []
        if not _reconnectable(fresh):
            return []
        served = []
        try:
            spec, image = pinned_spec(fresh, fetch, served=served)
        except connector.ConnectorError as exc:
            log.info("%s: not reconnected yet: %s", fresh.app_id, exc)
            return []
        waiting = list(Appliance.objects.filter(
            pk__in=Binding.objects.filter(app_id=fresh.app_id, ended=Binding.UNINSTALL).values("appliance_id"))
            .values_list("key", flat=True))
        from appliance_history.store import FenceUnavailable

        # Strict: connecting starts reading again, so no history writer may race it. Without the fence
        # nothing changes now; reconnect_due tries again.
        try:
            with history_fence(waiting, strict=True), rules._lock, transaction.atomic():
                return _reconnect_locked(install, image, spec, served, fetch)
        except FenceUnavailable as exc:
            log.info("%s: not reconnected yet (history fence: %s)", fresh.app_id, exc)
            return []


def _reconnect_locked(install, image, spec, served, fetch):
    """:func:`reconnect_after_install` under the fence, ``rules._lock`` and a transaction."""
    from broker.models import AppInstall, AuditEntry

    from . import rules, worker

    install = AppInstall.objects.select_for_update().filter(pk=install.pk).first()
    if install is None or not install.enabled or (install.manifest_image or "") != image:
        return []
    if not live(install, image) or not identity_ok(install, served, need=fetch is None):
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


def admitted_now(install):
    """The admitted image ``install`` runs right now, asked of the supervisor (not its cached view):
    "" for an app the hub doesn't run in a container, the image when the live one is the verified and
    admitted one, else None (held: nothing app-bound is sent, no answer accepted). Reads the install
    row fresh."""
    from broker import remote
    from broker.models import AppInstall

    if install is None:
        return None
    pk = getattr(install, "pk", install)
    row = AppInstall.objects.filter(pk=pk).first()
    if row is None:
        return None
    image = _ticket_image(row.runtime, row.enabled, row.manifest_image, row.admitted_image)
    if not image:
        return image
    live = remote.live_image(row, fresh=True)
    if live == "off":
        # No supervisor configured: nothing can say which build runs behind the app's address, so a
        # container app is held (never sent app-bound data directly, no answer accepted).
        return None
    from broker.services import _same_build

    if live and _same_build(live, image):
        return image
    return None


def fence(install):
    """Why the hub can't talk to connector ``install`` now, as a command reason, or None when it can: the
    connector fence. It never changes what an appliance's contract allows (``registry.last_admitted`` is
    the same in every install state); it only says the connector can't push, register or execute, so a
    command to its appliances is refused with this reason instead of being sent.

    ``no_connector`` (no install), ``not_bound`` (disabled), ``not_admitted`` (a container whose manifest
    isn't verified against the image admission named, e.g. a held rebuild), ``not_ready`` (the supervisor
    doesn't run the admitted build now: stopped, failed, mid-update, or no supervisor)."""
    from broker.models import AppInstall

    if install is None:
        return "no_connector"
    row = AppInstall.objects.filter(pk=getattr(install, "pk", install)).first()
    if row is None:
        return "no_connector"
    if not row.enabled:
        return "not_bound"
    if row.is_container and not admitted_build(row):
        return "not_admitted"
    if admitted_now(row) is None:
        return "not_ready"
    return None


def admitted(install):
    """Whether the hub may talk to ``install`` for appliances now (:func:`admitted_now`)."""
    return admitted_now(install) is not None


def live(install, image):
    """Whether ``image`` (a ticket's or a pin's) is the admitted build ``install`` runs right now, the
    supervisor asked now, not the hub's rows or its cached view: what every commit of a connector's
    answer (a decoded reading, a status, a mapping spec) checks under its locks, after the answer came
    back. "" (not a container) holds while the install is still one the hub runs itself."""
    if image is None or install is None:
        return False
    now = admitted_now(install)
    if now is None:
        return False
    if not image or not now:
        return image == now
    from broker.services import _same_build

    return _same_build(now, image)


def stage_image(record, entry):
    """Before an update asks for catalog ``entry``'s image (an update, a rebuild): stage it, and when
    its publisher differs from the admitted one, end the app's bindings first, committed, so no old
    binding vouches for the replacement. Returns the appliances that lost their connector."""
    from broker import catalog, leases
    from broker.models import AppInstall

    from . import rules

    new = catalog.publisher_of(entry)
    image = (entry or {}).get("image") or ""
    with history_fence(_bound_keys(record)), leases.fence(), rules._lock:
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
RETOKENED = "retokened"


def _needs_token(row, image):
    """Whether connector ``row``'s current token was minted for another build than ``image`` (a token
    identifies one build: ``broker.tokens.minted_for``), so admitting ``image`` mints it a new one."""
    from broker import tokens

    from broker.services import hub_builds

    return hub_builds(row) and not tokens.minted_for(row, row.generation, image)


def _send_token(row):
    """After a commit that minted ``row`` a token for its new build: send it to the supervisor, which
    restarts the connector with it. A failure leaves it pending (``settings_pending``): the previous
    token's writes are refused for the new build meanwhile, and ``app_autoupdate`` sends it again."""
    from broker import services

    try:
        if services.put_settings(row) is None:
            log.info("%s: new token for its build not sent yet; resent later", row.app_id)
    except Exception as exc:  # noqa: BLE001 - resent by app_autoupdate
        log.warning("%s: new token for its build not sent: %s; resent later", row.app_id, exc)


def _still_running(row, image):
    """Whether ``image`` (the build ``row``'s stored manifest was verified against) is the one the
    supervisor runs now. After a hub-driven build change (an update, a rebuild, a rollback) the stored
    one is the build before it until a fetch verifies the new one; admitting or re-tokening on it then
    would hand the old build's token to the new container (its writes attributed to the old build). Not
    known (the supervisor can't say, or isn't configured for a container): held, as any unverified
    image is; the next verified fetch admits. No build change can land between this check and the
    commit: each one is the hub's and holds the app's update lease, which excludes this admission's."""
    from broker import remote
    from broker.services import _same_build

    live = remote.running_image(row)
    if live == "":
        return True  # not a container the supervisor runs
    if live is None or not _same_build(live, image):
        log.info("%s: stored manifest image %s isn't verified as the one running (%s); not admitted yet",
                 row.app_id, (image or "")[-19:], (live or "unknown")[-19:])
        return False
    return True


def admit_running(install):
    """After a manifest was verified against the running image (committed): admit that image.

    The admitted image already: nothing. The staged one: admitted with its staged publisher. Any other
    image: looked up in the catalog by digest; admitted with the listing's publisher, :data:`HELD`
    (not admitted, tried again by the worker's housekeeping) when the catalog can't be read or doesn't
    list it. A publisher change ends the bindings first.

    A token identifies one build: a connector whose token was minted for another build than the one
    admitted (an update, a same-version rebuild, a swap under the hub) gets a new token minted for it in
    the same transaction. The previous one stays accepted for calls until the new one is seen, but no
    write signed with it is committed as the new build's (``broker.tokens.still_current``). The new one
    is sent to the supervisor after the commit. Returns "admitted", :data:`RETOKENED` (admitted already;
    only the token was minted), "unchanged" or :data:`HELD`. Raises ``leases.Busy`` when another
    operation holds the app (it admits itself)."""
    from broker import catalog, leases, oplog, tokens
    from broker.models import AdmittedBuild, AppInstall, AuditEntry
    from broker.services import _same_build

    from . import registry, rules

    with leases.held(install.app_id, "admit"):
        row = AppInstall.objects.filter(pk=install.pk).first()
        if row is None or not row.is_container or not row.manifest_image:
            return "unchanged"
        image = row.manifest_image
        new = row.publisher
        already = _same_build(image, row.admitted_image)
        if already and not _needs_token(row, image):
            return "unchanged"
        # Settle before re-pair (broker.oplog.settle, as every re-pair does): an image-changing request
        # still on its way (a restarted hub's, its reply lost) could land after this admission and run
        # another build under the token admitted here. Each one is refused, applied or marked dead first.
        if not oplog.settle(row.app_id):
            return HELD
        row = AppInstall.objects.filter(pk=install.pk).first()  # an applied one put its version on what runs
        if row is None:
            return "unchanged"
        if not _still_running(row, image):
            return HELD
        if already:
            pass  # only its token is minted
        elif row.pending_image and _same_build(image, row.pending_image):
            new = row.pending_publisher
        else:
            try:
                listed = catalog.by_image(row.app_id, image)
            except catalog.CatalogError as exc:
                log.warning("%s: running image not admitted yet (catalog: %s)", row.app_id, exc)
                return HELD
            if listed is None:
                log.warning("%s: running image %s isn't in the catalog; not admitted", row.app_id, image)
                detail = f"{image[-19:]}: not in the catalog"
                last_denial = (AuditEntry.objects.filter(app_id=row.app_id, op="apps.admit").order_by("-pk")
                               .values_list("allowed", "detail").first())
                if last_denial != (False, detail):  # once per image held, not on every pass
                    AuditEntry.record(row.app_id, "apps.admit", False, detail)
                return HELD
            new = listed.publisher
        with history_fence(_bound_keys(row)), leases.fence(), rules._lock:
            locked = lock_identity(row.pk)
            if locked is None or not _same_build(locked.manifest_image, image):
                return HELD  # another fetch replaced it meanwhile; that one admits
            fields, ended = [], []
            admitting = not _same_build(locked.admitted_image, image)
            if admitting:
                # Its contracts are bound to this build (M5 plan §12.6): an extension not approved for
                # (this image digest, its schema digest) holds the image, so it gets no ticket and no
                # dispatch until an admin approves it.
                verdict = registry.admission(row.app_id, image, locked.manifest, new)
                if not verdict.ok:
                    log.warning("%s: image %s held: %s", row.app_id, image[-19:], verdict.reason)
                    detail = f"{image[-19:]}: {verdict.reason}"[:300]
                    last_denial = (AuditEntry.objects.filter(app_id=row.app_id, op="apps.admit")
                                   .order_by("-pk").values_list("allowed", "detail").first())
                    if last_denial != (False, detail):
                        AuditEntry.record(row.app_id, "apps.admit", False, detail)
                    return HELD
                registry.record(row.app_id, image, locked.manifest, new)
                old = locked.publisher or ""
                ended = unbind_all(locked, Binding.PUBLISHER_CHANGED) if _publisher_changed(old, new) else []
                locked.publisher, locked.admitted_image = new or "", image
                fields += ["publisher", "admitted_image"]
                if _same_build(locked.pending_image, image):
                    locked.pending_publisher, locked.pending_image = "", ""
                    fields += ["pending_publisher", "pending_image"]
            if fields:
                locked.save(update_fields=[*fields, "updated"])
            retoken = _needs_token(locked, image)
            if retoken:
                # The attempt's one mint, unless the install holds a generation minted for this build
                # already (a failed update or a rollback back on the build it ran): rebound to that one,
                # nothing minted or overwritten. Either way through settings_pending: the token the app
                # runs stays accepted for calls until the new one is seen, but no write signed with a
                # token minted for another build commits as this build's (tokens.still_current).
                held = locked.previous_generation if locked.settings_pending else None
                if held and tokens.minted_for(locked, held, image):
                    tokens.switch_generation(locked, held, previous=locked.generation)
                else:
                    tokens.switch_generation(
                        locked, tokens.next_generation(locked.app_id, locked.generation, image=image))
            if not fields and not retoken:
                return "unchanged"
            # Proof of admission (append-only): what a rollback to this build restores, and nothing else.
            AdmittedBuild.note(locked, image, locked.publisher,
                               locked.generation if tokens.minted_for(locked, locked.generation, image) else None)
            if admitting:
                AuditEntry.record(row.app_id, "apps.admit", True,
                                  f"{image[-19:]} from {new or 'an unknown publisher'}"
                                  f"{f'; {len(ended)} appliance(s) have no connector' if ended else ''}"[:300])
            if retoken:
                AuditEntry.record(row.app_id, "apps.token", True, f"new token for build {image[-19:]}")
        if retoken:
            _send_token(locked)
    install.publisher, install.admitted_image = locked.publisher, locked.admitted_image
    tokens.copy_generation(install, locked)
    return "admitted" if admitting else RETOKENED


def admit_due():
    """The worker's retry of :func:`admit_running` for container installs running an image that isn't
    admitted (the catalog couldn't be read, or an image swapped under the hub), or a connector whose
    token wasn't minted for the build it runs. Never raises."""
    from broker import leases
    from broker.models import AppInstall
    from broker.services import _same_build

    out = []
    for row in AppInstall.objects.filter(runtime=AppInstall.CONTAINER).exclude(manifest_image__isnull=True) \
            .exclude(manifest_image=""):
        if _same_build(row.manifest_image, row.admitted_image) and not _needs_token(row, row.manifest_image):
            continue
        try:
            if admit_running(row) in ("admitted", RETOKENED):
                out.append(row.app_id)
        except leases.Busy:
            continue
        except Exception:  # noqa: BLE001 - housekeeping
            log.exception("appliances: admitting %s failed", row.app_id)
    return out


# -- an admin clears a contract hold (Settings -> Apps -> <app> -> Manage, app_install --approve) --------

ContractHold = namedtuple("ContractHold", "image publisher review refused")
ContractHold.__doc__ = """What keeps the build an install runs from admission by its appliance types (M5 H2).
``review``: ``[(contract id, [authority changes])]`` an admin can approve (the strings admission logs);
``refused``: admission's reason when no approval can clear it (a malformed or non-additive declaration:
it needs a new build), else ""."""


def hold_token(hold):
    """What the admin was shown: an approval applies only while the hold is still exactly this."""
    return hashlib.sha256(json.dumps([hold.image, hold.review, hold.refused]).encode()).hexdigest()[:32]


def _admission_publisher(row, image, data=None):
    """The publisher :func:`admit_running` would admit ``image`` with: the admitted one, the staged one,
    else the catalog listing's (``row.publisher`` when the catalog can't say; that hold isn't a contract
    hold and admit_running reports it)."""
    from broker import catalog
    from broker.services import _same_build

    if _same_build(image, row.admitted_image):
        return row.publisher or ""
    if row.pending_image and _same_build(image, row.pending_image):
        return row.pending_publisher or ""
    try:
        listed = catalog.by_image(row.app_id, image, data)
    except catalog.CatalogError:
        listed = None
    return listed.publisher if listed is not None else (row.publisher or "")


def contract_hold(install, data=None):
    """The :class:`ContractHold` on the build ``install`` runs (its verified manifest), or None when that
    build is admitted or its appliance types don't hold it. Read only."""
    from broker.models import AppInstall
    from broker.services import _same_build

    from . import registry

    row = AppInstall.objects.filter(pk=install.pk).first()
    if row is None or not row.is_container or not row.manifest_image \
            or _same_build(row.manifest_image, row.admitted_image):
        return None
    image = row.manifest_image
    publisher = _admission_publisher(row, image, data)
    verdict = registry.admission(row.app_id, image, row.manifest, publisher)
    if verdict.ok:
        return None
    if verdict.review:
        return ContractHold(image, publisher, [(cid, list(ch)) for cid, ch in verdict.review], "")
    return ContractHold(image, publisher, [], verdict.reason)


NOTHING, CHANGED, REFUSED, QUEUED = "nothing", "changed", "refused", "queued"


def approve_held(install, by, seen=None, via=""):
    """An admin approves the appliance types holding the build ``install`` runs: ``registry.approve`` for
    that (image, schema) pair, then admission again, so the app is admitted without a reinstall.

    ``seen`` is the :func:`hold_token` of what the admin was shown (the Manage page); when the hold is no
    longer that, nothing is approved (:data:`CHANGED`). None (``app_install --approve``, itself the
    consent) approves what holds it now and the caller prints it. Returns ``(hold, outcome)``: outcome is
    :data:`NOTHING` (nothing held it), :data:`CHANGED`, :data:`REFUSED` (no approval clears it),
    :data:`QUEUED` (approved; another operation holds the app and the worker's ``admit_due`` admits it)
    or what :func:`admit_running` returned (``"admitted"``, ``HELD`` for a reason that isn't its types)."""
    from broker import leases
    from broker.models import AppInstall, AuditEntry
    from broker.services import _same_build

    from . import registry

    hold = contract_hold(install)
    if hold is None:
        return None, NOTHING
    if seen is not None and seen != hold_token(hold):
        return hold, CHANGED
    if hold.refused:
        return hold, REFUSED
    row = AppInstall.objects.get(pk=install.pk)
    if not _same_build(row.manifest_image, hold.image):
        return hold, CHANGED  # another build was verified meanwhile: the admin didn't see that one
    try:
        registry.approve(row.app_id, hold.image, row.manifest, by, hold.publisher)
    except registry.RegistryError as exc:
        return hold._replace(review=[], refused=str(exc)), REFUSED
    who = getattr(by, "get_username", lambda: "")() or via or "an admin"
    what = "; ".join(f"{cid} ({', '.join(ch)})" for cid, ch in hold.review)
    AuditEntry.record(row.app_id, "apps.approve_types", True, f"{hold.image[-19:]}: {what}; by {who}"[:300])
    try:
        outcome = admit_running(row)
    except leases.Busy:
        outcome = QUEUED
    return hold, outcome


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

class _Moved(Exception):
    pass


def reconcile():
    """Make the shadow column agree with the bindings; give an appliance written by the previous image
    (a shadow and no binding rows at all) its binding. Never ends a binding or brings an ended one
    back, and reads no catalog. Locks in the hub's order: the installs named (pk order), then the
    appliances (pk order), then their bindings. Returns a list of what it did."""
    from broker.models import AppInstall

    for _attempt in range(5):
        try:
            with transaction.atomic():
                return _reconcile_locked(AppInstall)
        except _Moved:
            continue
    log.warning("appliances: reconcile: connectors kept changing; tried again next start")
    return []


def _named_installs(AppInstall):
    ids = set(Appliance.objects.exclude(legacy_install_id=None).values_list("legacy_install_id", flat=True))
    ids |= set(Binding.objects.filter(until__isnull=True).values_list("install_id", flat=True))
    return {i for i in ids if i is not None}


def _reconcile_locked(AppInstall):
    did = []
    ids = _named_installs(AppInstall)
    list(AppInstall.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))
    appliances = list(Appliance.objects.select_for_update().order_by("pk"))
    active_rows = {b.appliance_id: b for b in Binding.objects.select_for_update()
                   .filter(appliance_id__in=[a.pk for a in appliances], until__isnull=True).order_by("appliance_id")}
    if not _named_installs(AppInstall) <= ids:
        raise _Moved()  # a connector came in before the locks: take them again, in order
    for a in appliances:
        b = active_rows.get(a.pk)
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
           "admitted", "admitted_build", "bind", "bound_to", "candidates", "capture", "check", "check_key", "connector_of",
           "create_appliance", "current_pin", "end", "mapping_stamp", "Pin", "pinned_mapping_spec", "pinned_spec", "reconcile", "reconnect_after_install",
           "live", "reconnect_due", "stage_image", "still", "ticket", "trusted_publisher", "unbind_all", "uninstall_snapshot",
           "uninstall_token", "PENDING", "CANCELLED"]
