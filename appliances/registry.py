"""The hub's appliance contract registry (M5 plan §3, §12.6; seam S1/S12).

Base types (``lights/1``, ``pet_feeder/1``, ``water_heater/1``, ``heat_pump/1``) come from the hub's own
bdh-sdk (``bdh_sdk.appliance_contracts.BASE``). Extensions (``petkit.feeder/1``) come from connector
manifests and are stored as :class:`~appliances.models.ApplianceContract` rows, one per id, holding the
schema the admitted image declared. Every rule (namespace, prefix, additive minor, authority changes,
canonical digest) is the SDK's: this module only stores, looks up and gates.

Approval is bound to the pair (verified image digest, canonical schema digest) at admission
(:func:`admission`): an image whose extensions aren't approved is HELD (no ticket, no dispatch). A first
declaration or any authority change (a new control, a widened range or enum, a looser rate or guest
flag, a removed confirmation) needs an admin (:func:`approve`); sensors-only additions and narrowing are
approved automatically. An approval is never deleted, so a rollback to a build approved before is
admitted at once.
"""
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
    """The extension ``contract_id`` as last admitted (an SDK ``Extension``), or None."""
    row = _row(contract_id)
    if row is None:
        return None
    try:
        return contracts.Contract.from_dict(row.schema)
    except (TypeError, ValueError):
        log.warning("appliance contract %s: stored schema no longer parses", contract_id)
        return None


def get(what):
    """The effective contract for a base or extension id, or for an appliance (its connector's contract),
    or None when unknown. Extensions come back merged with their base (``effective``)."""
    contract_id = contract_id_of(what) if not isinstance(what, str) else what
    if not isinstance(contract_id, str):
        return None
    if contract_id in contracts.BASE:
        return contracts.BASE[contract_id]
    if not contracts.is_extension_id(contract_id):
        return None
    ext = stored(contract_id)
    if ext is None:
        return None
    try:
        return contracts.effective(ext)
    except ValueError:
        return None


def contract_id_of(appliance):
    """The contract an appliance follows: the one its newest binding was made with (an extension id for a
    connector that declared one), else its base type."""
    from .models import Binding

    pk = getattr(appliance, "pk", None)
    base = getattr(appliance, "type", None)
    if pk is None:
        return base
    got = (Binding.objects.filter(appliance_id=pk).order_by("-since", "-pk")
           .values_list("contract", flat=True).first())
    if got and contracts.is_extension_id(got) and allowed(got, base):
        return got
    return base


def allowed(contract_id, base_type):
    """Whether an appliance of ``base_type`` may follow ``contract_id`` (itself, or a stored extension of
    it)."""
    if contract_id == base_type:
        return base_type in contracts.BASE
    ext = stored(contract_id)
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
        if old is not None and not contracts.is_additive(old, d.contract):
            if not _approved_any(d.contract.id, d.digest):
                return Verdict(False, f"{d.contract.id}: not an additive change of the one in use "
                                      "(a new major id is needed)")
        prior = old if old is not None else _last_approved(d.contract.id)
        changes = contracts.authority_changes(prior, d.contract) if prior is not None \
            else contracts.authority_changes(None, d.contract)
        if changes:
            review.append((d.contract.id, changes))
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
    return [d.contract.id for d in items]


def approve(app_id, image, manifest, by, publisher=""):
    """An admin approved ``image``'s extensions (the install/manage page, M5 H2): every declared pair is
    approved, so the next admission pass admits it. Raises :class:`RegistryError` for a manifest that
    can't be admitted at all (non-additive, foreign namespace)."""
    items = declared(app_id, manifest, publisher)
    with transaction.atomic():
        for d in items:
            old = stored(d.contract.id)
            if old is not None and not contracts.is_additive(old, d.contract) \
                    and not _approved_any(d.contract.id, d.digest):
                raise RegistryError(f"{d.contract.id}: not an additive change of the one in use")
            _approve_pair(app_id, image, d, by)
    return [d.contract.id for d in items]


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
