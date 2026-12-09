"""The hub's appliance contract registry (M5 plan §3, §12.6; seam S1/S12).

Base types (``lights/1``, ``pet_feeder/1``, ``water_heater/1``, ``heat_pump/1``, ``generator/1``) come from the hub's own
bdh-sdk (``bdh_sdk.appliance_contracts.BASE``). Extensions (``petkit.feeder/1``) come from connector
manifests and are stored as :class:`~appliances.models.ApplianceContract` rows, one per id, holding the
schema the admitted image declared. Every rule (namespace, prefix, additive minor, authority changes,
canonical digest) is the SDK's: this module only stores, looks up and gates.

Approval is bound to the pair (verified image digest, canonical schema digest) at admission
(:func:`admission`): an image whose extensions aren't approved is HELD (no ticket, no dispatch). A first
declaration or any authority change needs an admin (:func:`approve`): a new control, a widened range or
enum, a rate that can't be proven no looser over every rolling window (:func:`looser_rate`), a guest
flag, a removed confirmation, and also a narrowed numeric range (not refused as non-additive, not
approved automatically either). Sensors-only additions are approved automatically. An approval is never
deleted, so a rollback to a build approved before is admitted at once.

Admission also compares what the connector's **bound appliances run under** before and after
(:func:`bound_changes`): the effective contract (base merged with extension, every appliance cap) of
each extension an active binding follows now, against the new image's, or against the bare base type
when the new image drops it. A drop or merge that loosens anything waits for an admin too.

**Live lookups** (:func:`get`, :func:`allowed`) resolve an extension only through the install that
declares it. A container: the schema approved for its *admitted* image (the approval rows are bound to
that image digest at admission), so while a rebuild is held its appliances keep the admitted build's
contract and caps. An in-process app: the schema its manifest declares, while that pair is approved.
The stored :class:`~appliances.models.ApplianceContract` row (the schema last admitted, mutable) is read
by admission alone, to compare a new build with the one in use; approvals for any image other than the
admitted one (older builds) are never read live, only once a rollback re-admits that image. With no
approved build an appliance follows its base type.
"""
import hashlib
import logging
from dataclasses import dataclass, field

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

log = logging.getLogger(__name__)

MAX_EXTENSIONS = 16


class RegistryError(ValueError):
    """A manifest's extensions can't be admitted (the message says why, for the audit log)."""


def first_party(publisher):
    """Whether ``publisher`` (a catalog-verified GitHub account) may declare base types."""
    return bool(publisher) and publisher in tuple(getattr(settings, "FIRST_PARTY_PUBLISHERS", ()))


def _row(contract_id):
    from .models import ApplianceContract

    return ApplianceContract.objects.filter(id=contract_id).first()


def stored(contract_id):
    """The extension ``contract_id`` as last admitted (an SDK ``Extension``), or None. For admission's
    comparisons only, never a live lookup (module docstring)."""
    row = _row(contract_id)
    if row is None:
        return None
    try:
        return contracts.Contract.from_dict(row.schema)
    except (TypeError, ValueError):
        log.warning("appliance contract %s: stored schema no longer parses", contract_id)
        return None


def _admitted_manifest(install):
    """``(image key, manifest)`` of an in-process app (key ""; the hub runs what it has), whatever its
    state. None for a container (its authority comes from its admitted image's approvals) and when there
    is no manifest."""
    if install is None or install.manifest is None or install.is_container:
        return None
    return "", install.manifest


def _approved_for_image(install, contract_id):
    """Extension ``contract_id`` as approved for ``install``'s admitted image (the newest approval when
    there is more than one), or None. Whatever the install's state (r2 ruling 1: a held rebuild keeps the
    last approved authority; disabling or stopping an install changes nothing here)."""
    from .models import ContractApproval

    if install is None or not install.admitted_image:
        return None
    key = _image_key(install.admitted_image)
    if not key:
        return None
    rows = (ContractApproval.objects.filter(image_digest=key, contract_id=contract_id).exclude(schema={})
            .order_by("-approved_at", "-pk").values_list("schema", "schema_digest"))
    for schema, digest in rows:
        try:
            c = contracts.Contract.from_dict(schema)
            contracts.validate_extension(c, install.app_id)
            if c.id != contract_id or contracts.schema_digest(c) != digest:
                continue
        except (TypeError, ValueError, KeyError):
            continue
        return c
    return None


def admitted_extension(install, contract_id):
    """Extension ``contract_id`` as ``install``'s admitted build declared it, approved; else None. The live
    lookup every consumer uses (reads, history, view, command, guest filter) and the same answer as
    :func:`last_admitted`: install state (enabled, disabled, stopped, failed, mid-update, held) never
    changes an appliance's authority. A connector that isn't running is fenced separately
    (``bindings.fence``): it can't push, register or execute, and commands to its appliances are refused
    with the fence reason, never re-evaluated under a looser contract."""
    return last_admitted(install, contract_id)


def last_admitted(install, contract_id):
    """Extension ``contract_id`` as the build ``install`` last admitted declared it, approved; else None.
    Never depends on the install's state (enabled, disabled, stopped, failed, mid-update): it is both what
    an enabled install's appliances follow and the "before" side of every admission.

    A container: the schema approved for its *admitted image* (``ContractApproval``, bound to that image
    digest at admission), never the manifest of what it runs now: while a rebuild is held, its appliances
    keep the admitted build's contract and every cap, not their base type. An in-process app: its
    manifest's declaration, when that pair is approved."""
    from .models import ContractApproval

    if install is None or not contracts.is_extension_id(contract_id):
        return None
    if install.is_container:
        return _approved_for_image(install, contract_id)
    got = _admitted_manifest(install)
    if got is None:
        return None
    key, manifest = got
    for item in manifest.get("extensions") or ():
        if not isinstance(item, dict) or not isinstance(item.get("contract"), dict):
            continue
        if item["contract"].get("id") != contract_id:
            continue
        try:
            c = contracts.Contract.from_dict(item["contract"])
            digest = contracts.schema_digest(c)
            contracts.validate_extension(c, install.app_id)
        except (TypeError, ValueError, KeyError):
            return None
        if c.id != contract_id or item.get("schema_digest") != digest:
            return None
        if not ContractApproval.objects.filter(image_digest=key, schema_digest=digest,
                                               contract_id=contract_id).exists():
            return None
        return c
    return None


def admitted_drop(install, contract_id):
    """Whether ``install``'s admitted build stops declaring extension ``contract_id`` with that drop
    approved for that build (``_approve_drop``, by an admin or at admission): its appliances then follow
    their base type, with the base type's authority and caps. False for a build that still declares it, and
    for a drop nobody approved (no authority at all: see ``execute_path.effective_contract``)."""
    from .models import ContractApproval

    if install is None or not contracts.is_extension_id(contract_id):
        return False
    if install.is_container:
        key = _image_key(install.admitted_image) if install.admitted_image else ""
        if not key:
            return False
    else:
        got = _admitted_manifest(install)
        if got is None:
            return False
        key, manifest = got
        if any(isinstance(i, dict) and isinstance(i.get("contract"), dict)
               and i["contract"].get("id") == contract_id for i in manifest.get("extensions") or ()):
            return False
    return ContractApproval.objects.filter(image_digest=key, contract_id=contract_id,
                                           schema_digest=_drop_digest(contract_id)).exists()


def owner_install(contract_id):
    """The install of the app whose namespace ``contract_id`` is in (``petkit`` for ``petkit.feeder/1``)."""
    from broker.models import AppInstall

    owner = contract_id.split(".", 1)[0]
    return AppInstall.objects.filter(app_id=owner).first()


def _effective(ext):
    """The SDK's ``effective`` merge, with every appliance cap kept: the SDK keeps the one with the lower
    per-second rate, but two caps over different windows (1/min and 59/h) each limit something the other
    doesn't, so the hub enforces both (``control.rate.caps`` reads ``appliance_caps``)."""
    try:
        merged = contracts.effective(ext)
    except ValueError:
        return None
    base = contracts.BASE.get(ext.extends)
    caps = [r["appliance_cap"] for r in (getattr(base, "rate", None) or {}, ext.rate or {})
            if r.get("appliance_cap")]
    if len(caps) > 1:
        object.__setattr__(merged, "rate", {**(merged.rate or {}), "appliance_caps": caps})
    return merged


def get(what):
    """The effective contract for a base or extension id, or for an appliance (what its active connector's
    admitted, approved image declares), or None when unknown. Extensions come back merged with their base
    (``effective``). An appliance whose extension isn't admitted and approved now follows its base type."""
    if isinstance(what, str):
        if what in contracts.BASE:
            return contracts.BASE[what]
        if not contracts.is_extension_id(what):
            return None
        ext = admitted_extension(owner_install(what), what)
        return _effective(ext) if ext is not None else None
    base = getattr(what, "type", None)
    ext = _active_extension(what)
    if ext is not None:
        got = _effective(ext)
        if got is not None:
            return got
    return contracts.BASE.get(base)


def _active_extension(appliance):
    """The extension ``appliance``'s active binding follows, resolved through that binding's install (see
    :func:`admitted_extension`), or None (no binding, a base type, or nothing admitted and approved)."""
    from .models import Binding

    pk = getattr(appliance, "pk", None)
    base = getattr(appliance, "type", None)
    if pk is None:
        return None
    b = Binding.objects.filter(appliance_id=pk, until__isnull=True).select_related("install").first()
    if b is None or not contracts.is_extension_id(b.contract):
        return None
    ext = admitted_extension(b.install, b.contract)
    return ext if ext is not None and ext.extends == base else None


def contract_id_of(appliance):
    """The contract an appliance follows now: its active binding's extension when that is admitted and
    approved (:func:`get`), else its base type."""
    ext = _active_extension(appliance)
    return ext.id if ext is not None else getattr(appliance, "type", None)


def allowed(contract_id, base_type, install):
    """Whether an appliance of ``base_type`` read by ``install`` may follow ``contract_id``: the base type
    itself, or an extension of it that ``install``'s admitted image declares and that is approved."""
    if contract_id == base_type:
        return base_type in contracts.BASE
    ext = admitted_extension(install, contract_id)
    return ext is not None and ext.extends == base_type


def sensors(what):
    """``{sensor: SensorDef}`` of the effective contract; {} when unknown."""
    c = get(what)
    return dict(c.sensors) if c is not None else {}


def check_values(values, what):
    """``ap.check_values`` against the effective contract (base plus extension sensors): an extension
    sensor not in the admitted schema, or of the wrong kind, raises ``ValueError``."""
    c = get(what)
    if c is None:
        raise ValueError(f"unknown appliance type {what!r}")
    ap._dict("values", values)
    out = {}
    for sensor, value in values.items():
        ap._name("sensor id", sensor)
        d = c.sensors.get(sensor)
        if d is None:
            raise ValueError(f"{c.id} has no sensor {sensor!r}")
        out[sensor] = ap._value(sensor, value, d.kind)
    return out


# -- manifests ---------------------------------------------------------------------------------------

@dataclass
class Declared:
    contract: object  # the SDK Contract / Extension
    digest: str


def declared(app_id, manifest, publisher=""):
    """The extensions ``manifest`` declares, checked: each one's recomputed canonical digest equals the one
    it states, its namespace is ``app_id``, it extends a known base, and only a first-party publisher may
    state a base type (which must then be the hub's own, unchanged). Raises :class:`RegistryError`."""
    raw = (manifest or {}).get("extensions") or []
    if not isinstance(raw, list) or len(raw) > MAX_EXTENSIONS:
        raise RegistryError(f"extensions must be a list of at most {MAX_EXTENSIONS}")
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"contract", "schema_digest"}:
            raise RegistryError("each extension is {contract, schema_digest}")
        try:
            c = contracts.Contract.from_dict(item["contract"])
            digest = contracts.schema_digest(c)
        except (TypeError, ValueError, KeyError) as exc:
            raise RegistryError(f"extension doesn't parse: {exc}") from None
        if item["schema_digest"] != digest:
            raise RegistryError(f"{c.id}: its schema digest doesn't match its schema")
        if c.id in seen:
            raise RegistryError(f"{c.id} is declared twice")
        seen.add(c.id)
        if c.extends is None:
            if not first_party(publisher):
                raise RegistryError(f"{c.id}: only a first-party publisher may declare a base type")
            if c.id not in contracts.BASE or contracts.schema_digest(contracts.BASE[c.id]) != digest:
                raise RegistryError(f"{c.id}: this hub doesn't have that base type")
            continue  # the hub's own, unchanged: nothing to store
        try:
            contracts.validate_extension(c, app_id)
        except ValueError as exc:
            raise RegistryError(str(exc)) from None
        # §13.1: every control of the effective contract has exactly one settle class (state + changes,
        # a malformed observe: rejected here, never defaulted to "no sensor").
        from .control.common import SettleClassError, check_settle_classes

        try:
            check_settle_classes(contracts.effective(c))
        except (SettleClassError, ValueError) as exc:
            raise RegistryError(f"{c.id}: {exc}") from None
        out.append(Declared(c, digest))
    types = [t for t in (manifest or {}).get("appliance_types") or () if isinstance(t, str)]
    for t in types:
        if contracts.is_extension_id(t) and t not in seen:
            raise RegistryError(f"{t} is listed in appliance_types but not declared")
    return out


def _image_key(image):
    """The digest part of an image reference (the approval is bound to the build, not the tag)."""
    image = image or ""
    return image.rpartition("@")[2] if "@" in image else image


# -- what needs an admin -------------------------------------------------------------------------------

def looser_rate(old, new):
    """Whether rate ``new`` may allow more than ``old`` over some rolling window (None = no limit).

    A limit ``n/w`` lets at most ``n·⌈T/w⌉`` through in any span of length ``T``. So ``new`` is no looser
    than ``old`` exactly when ``n_new·⌈w_old/w_new⌉ <= n_old`` (``w_new < w_old``), or ``n_new <= n_old``
    (``w_new >= w_old``). Comparing per-second rates isn't enough: 60/h has the per-second rate of 1/min
    but lets all 60 through in one minute. Anything unparseable counts as looser."""
    if old is None:
        return False
    if new is None:
        return True
    try:
        n_old, w_old = contracts.parse_rate(old)
        n_new, w_new = contracts.parse_rate(new)
    except ValueError:
        return True
    if w_new >= w_old:
        return n_new > n_old
    return n_new * -(-w_old // w_new) > n_old


def _numeric(c):
    return c.type in ("int", "num")


def narrowed(old, new):
    """Controls of ``old`` whose numeric range ``new`` narrows (same type and step)."""
    out = []
    for name, c in old.controls.items():
        n = new.controls.get(name)
        if n is not None and _numeric(c) and n.type == c.type and n.step == c.step \
                and (n.min > c.min or n.max < c.max):
            out.append(name)
    return out


def _with_old_observe(old, new):
    """``new`` with each control ``old`` has carrying ``old``'s observe rule (so the SDK's additivity check
    judges everything but the rule), or None when that can't be built. Each rule must still have a settle
    class (``declared`` checks the real one)."""
    raw = new.to_dict()
    changed = False
    for name, c in (old.controls or {}).items():
        d = raw["controls"].get(name)
        if d is not None and d.get("observe") != c.observe:
            d["observe"] = None if c.observe is None else dict(c.observe)
            changed = True
    if not changed:
        return new
    try:
        return contracts.Contract.from_dict(raw)
    except (TypeError, ValueError):
        return None


def additive(old, new):
    """The SDK's ``is_additive``, except that a narrowed numeric control range isn't refused (it goes to an
    admin like a widening: :func:`authority_changes`) and a changed ``observe`` rule isn't either (§13.5: how
    a result is checked isn't authority; the change is shown on the card or as a Connectors note, and every
    command keeps the rule frozen on it at accept). Everything else non-additive still needs a new id."""
    new = _with_old_observe(old, new)
    if new is None:
        return False
    if contracts.is_additive(old, new):
        return True
    names = narrowed(old, new)
    if not names:
        return False
    raw = new.to_dict()
    for name in names:
        c, d = old.controls[name], raw["controls"][name]
        d["min"], d["max"] = min(d["min"], c.min), max(d["max"], c.max)
    try:
        widened = contracts.Contract.from_dict(raw)
    except (TypeError, ValueError):
        return False
    return contracts.is_additive(old, widened)


def authority_changes(old, new):
    """What in ``new`` needs an admin, relative to ``old`` (None: a first declaration). The SDK's list, with
    every rate compared by :func:`looser_rate` (class quotas, control caps and the appliance cap) and a
    narrowed numeric range added."""
    out = list(contracts.authority_changes(old, new))
    if old is None:
        return out

    def add(text):
        if text not in out:
            out.append(text)

    if looser_rate(old.rate.get("appliance_cap"), new.rate.get("appliance_cap")):
        add("appliance cap loosened")
    for name, n in new.controls.items():
        c = old.controls.get(name)
        if c is None:
            continue
        for k in (*contracts.PRINCIPAL_CLASSES, "cap"):
            if looser_rate(c.rate.get(k), n.rate.get(k)):
                add(f"{name}: rate {k} loosened")
    for name in narrowed(old, new):
        add(f"{name}: range narrowed")
    return out


def _appliance_caps(c):
    """Every appliance cap an effective contract enforces (``control.rate.caps`` reads the same)."""
    r = getattr(c, "rate", None) or {}
    caps = [x for x in (r.get("appliance_caps") or ()) if x]
    if not caps and r.get("appliance_cap"):
        caps = [r["appliance_cap"]]
    return caps


def effective_changes(old, new):
    """:func:`authority_changes` between two *effective* contracts (base merged with extension, what an
    appliance follows at run time), with every appliance cap compared: each cap ``old`` enforced needs a
    cap in ``new`` that is no looser over every window (:func:`looser_rate`), else it was loosened. ``new``
    None (no contract at all) counts as a change."""
    if new is None:
        return ["no contract"]
    out = authority_changes(old, new)
    if old is None:
        return out
    new_caps = _appliance_caps(new)
    if any(all(looser_rate(c, n) for n in new_caps) for c in _appliance_caps(old)) \
            and "appliance cap loosened" not in out:
        out.append("appliance cap loosened")
    return out


def _drop_digest(contract_id):
    """The approval key (in place of a schema digest) for an image that stops declaring ``contract_id``:
    its appliances fall back to their base type. Never a real schema's digest."""
    return hashlib.sha256(f"dropped:{contract_id}".encode()).hexdigest()


@dataclass
class Bound:
    contract_id: str
    digest: str  # the new schema's digest, or _drop_digest when the new image drops it
    dropped: bool
    changes: list


def bound_changes(app_id, items):
    """For each extension an active binding of ``app_id``'s install follows *now* (its admitted image,
    approved), how the authority those appliances run under changes if the image declaring ``items`` is
    admitted: the effective contract now against the one after (the new declaration merged with its base,
    or the bare base when the new image drops it). Read under the admission locks."""
    from broker.models import AppInstall

    from .models import Binding

    install = AppInstall.objects.filter(app_id=app_id).first()
    if install is None:
        return []
    ids = sorted({c for c in Binding.objects.filter(install_id=install.pk, until__isnull=True)
                  .values_list("contract", flat=True) if contracts.is_extension_id(c)})
    new = {d.contract.id: d for d in items}
    out = []
    for cid in ids:
        for ext in _admitted_schemas(install, cid):
            now = _effective(ext)
            if now is None:
                continue
            d = new.get(cid)
            if d is not None:
                after = _effective(d.contract) if d.contract.extends == ext.extends else None
                out.append(Bound(cid, d.digest, False, effective_changes(now, after)))
            else:
                changes = effective_changes(now, contracts.BASE.get(ext.extends))
                out.append(Bound(cid, _drop_digest(cid), True,
                                 [f"dropped: follows {ext.extends}", *changes] if changes else []))
    return out


def _admitted_schemas(install, contract_id):
    """The "before" side of an admission for a retained binding on extension ``contract_id``: the schema
    the install's last admitted build declared (approved), whatever the install's state
    (:func:`last_admitted`; never the live, enabled-only lookup). A container with no admitted image yet
    that still holds such a binding (a row from before admissions were kept) compares against the
    contract's last approved schema: the stricter side. [] when there is nothing to lose."""
    ext = last_admitted(install, contract_id)
    if ext is None and install.is_container and not install.admitted_image:
        ext = _last_approved(contract_id)
        if ext is not None and ext.extends is None:
            ext = None
    return [ext] if ext is not None else []


# -- admission -----------------------------------------------------------------------------------------

@dataclass
class Verdict:
    ok: bool
    reason: str = ""
    review: list = field(default_factory=list)  # [(contract id, [authority changes])] waiting for an admin


def admission(app_id, image, manifest, publisher=""):
    """Whether ``image`` (with its verified ``manifest``) may be admitted, as far as its contracts go. Call
    inside the admission transaction: approvals made automatically here commit with the admission, and
    the stored schemas are updated with it (:func:`record`). Never raises."""
    from .models import ContractApproval

    try:
        items = declared(app_id, manifest, publisher)
    except RegistryError as exc:
        return Verdict(False, str(exc))
    key = _image_key(image)
    review = []
    for d in items:
        if ContractApproval.objects.filter(image_digest=key, schema_digest=d.digest).exists():
            continue
        old = stored(d.contract.id)
        if old is not None and not additive(old, d.contract):
            if not _approved_any(d.contract.id, d.digest):
                return Verdict(False, f"{d.contract.id}: not an additive change of the one in use "
                                      "(a new major id is needed)")
        prior = old if old is not None else _last_approved(d.contract.id)
        changes = authority_changes(prior, d.contract)
        if changes:
            review.append((d.contract.id, changes))
    # What the bound appliances run under, now against after (r2 HIGH): an extension the new image drops
    # leaves them on their base type, which may lack the extension's caps; a declared one may merge into a
    # looser effective contract than the raw comparison above shows.
    for b in bound_changes(app_id, items):
        if not b.changes or ContractApproval.objects.filter(image_digest=key, schema_digest=b.digest).exists():
            continue
        got = next((ch for cid, ch in review if cid == b.contract_id), None)
        if got is None:
            review.append((b.contract_id, list(b.changes)))
        else:
            got.extend(ch for ch in b.changes if ch not in got)
    if review:
        return Verdict(False, "needs approval: " + "; ".join(f"{cid} ({', '.join(ch)})" for cid, ch in review),
                       review=review)
    return Verdict(True)


def _approved_any(contract_id, digest):
    from .models import ContractApproval

    return ContractApproval.objects.filter(contract_id=contract_id, schema_digest=digest).exists()


def _last_approved(contract_id):
    from .models import ContractApproval

    row = ContractApproval.objects.filter(contract_id=contract_id).order_by("-approved_at", "-pk").first()
    if row is None or not row.schema:
        return None
    try:
        return contracts.Contract.from_dict(row.schema)
    except (TypeError, ValueError):
        return None


def record(app_id, image, manifest, publisher="", by=None):
    """At an admission :func:`admission` passed (same transaction): approve each declared pair that wasn't
    (automatically; ``by`` None), and store each extension's schema as the one in use."""
    items = declared(app_id, manifest, publisher)
    # Its own transaction (a savepoint inside the caller's): _store locks the row it updates, which
    # needs a transaction, and the pairs and schemas land together or not at all.
    with transaction.atomic():
        for d in items:
            _approve_pair(app_id, image, d, by)
            _store(app_id, d)
        # Review r1-4: a bound extension this build drops is recorded as dropped for it, whether the drop
        # needed an admin (approve_exact wrote it already) or narrowed and was admitted automatically. The
        # bound appliances then follow their base type's authority on this build (``admitted_drop``) and
        # never "no authority" because nobody had to approve.
        for b in bound_changes(app_id, items):
            if b.dropped:
                _approve_drop(app_id, image, b.contract_id, by)
    return [d.contract.id for d in items]


def approve(app_id, image, manifest, by, publisher=""):
    """An admin approved ``image``'s extensions (the install/manage page, M5 H2): every declared pair is
    approved, so the next admission pass admits it. Raises :class:`RegistryError` for a manifest that
    can't be admitted at all (non-additive, foreign namespace)."""
    items = declared(app_id, manifest, publisher)
    with transaction.atomic():
        for d in items:
            old = stored(d.contract.id)
            if old is not None and not additive(old, d.contract) \
                    and not _approved_any(d.contract.id, d.digest):
                raise RegistryError(f"{d.contract.id}: not an additive change of the one in use")
            _approve_pair(app_id, image, d, by)
        for b in bound_changes(app_id, items):
            if b.dropped and b.changes:
                _approve_drop(app_id, image, b.contract_id, by)
    return [d.contract.id for d in items]


def approve_exact(app_id, image, writes, by):
    """An admin approved exactly these pairs for ``image`` (:mod:`appliances.approval`'s snapshot, checked
    under the install's lock against what the admin was shown): ``writes`` is ``[(contract id, schema
    digest, schema dict)]``, a schema of None approving that ``image`` drops the contract. Nothing is
    re-derived from the install's current manifest."""
    from .models import ContractApproval

    key = _image_key(image)
    with transaction.atomic():
        for cid, digest, schema in writes:
            if schema is None:
                _approve_drop(app_id, image, cid, by)
                continue
            if ContractApproval.objects.filter(image_digest=key, schema_digest=digest).exists():
                continue
            try:
                with transaction.atomic():
                    ContractApproval.objects.create(
                        app_id=app_id, image_digest=key, schema_digest=digest, contract_id=cid, schema=schema,
                        approved_by_id=getattr(by, "pk", None), approved_at=timezone.now())
            except IntegrityError:
                pass  # approved meanwhile


def _approve_drop(app_id, image, contract_id, by):
    """An admin approved that ``image`` drops ``contract_id`` (its appliances follow their base type).
    Never deleted, like every approval: a rollback to this build is admitted at once."""
    from .models import ContractApproval

    key, digest = _image_key(image), _drop_digest(contract_id)
    if ContractApproval.objects.filter(image_digest=key, schema_digest=digest).exists():
        return
    try:
        with transaction.atomic():
            ContractApproval.objects.create(
                app_id=app_id, image_digest=key, schema_digest=digest, contract_id=contract_id, schema={},
                approved_by_id=getattr(by, "pk", None), approved_at=timezone.now())
    except IntegrityError:
        pass


def _approve_pair(app_id, image, d, by):
    from .models import ContractApproval

    key = _image_key(image)
    if ContractApproval.objects.filter(image_digest=key, schema_digest=d.digest).exists():
        return
    try:
        with transaction.atomic():
            ContractApproval.objects.create(
                app_id=app_id, image_digest=key, schema_digest=d.digest, contract_id=d.contract.id,
                schema=d.contract.to_dict(), approved_by_id=getattr(by, "pk", None), approved_at=timezone.now())
    except IntegrityError:
        pass  # approved meanwhile


def _store(app_id, d):
    from .models import ApplianceContract

    c, now = d.contract, timezone.now()
    row = ApplianceContract.objects.select_for_update().filter(id=c.id).first()
    if row is None:
        try:
            with transaction.atomic():
                ApplianceContract.objects.create(
                    id=c.id, minor=c.minor, extends=c.extends or "", owner_app_id=app_id, schema=c.to_dict(),
                    digest=d.digest, sensitivity=c.sensitivity, first_seen=now, updated=now)
            return
        except IntegrityError:  # stored meanwhile: lock it and update like any other
            row = ApplianceContract.objects.select_for_update().get(id=c.id)
    if row.digest != d.digest:
        row.minor, row.schema, row.digest, row.sensitivity, row.updated = (
            c.minor, c.to_dict(), d.digest, c.sensitivity, now)
        row.save(update_fields=["minor", "schema", "digest", "sensitivity", "updated"])


def pending(install):
    """For the install/manage page (H2): ``[(contract id, [authority changes])]`` waiting for an admin for
    the image ``install`` runs, [] when nothing waits."""
    if install is None or not install.manifest_image:
        return []
    v = admission(install.app_id, install.manifest_image, install.manifest, install.publisher)
    return v.review
