"""An admin clears what holds a build by its appliance types (M5 H2): Settings -> Apps -> <app> -> Manage,
and ``manage.py app_install --approve``.

One :class:`Snapshot` of the hold, read from one row, is what the page renders, what its token names and
what an approval writes. The token is a hash of the image digest, the publisher, the exact approval pairs
(contract id, schema digest) and the changes shown. :func:`approve` re-reads the hold under the app's
lease and the install row's lock, approves only when it still equals the snapshot the admin saw (else
:data:`CHANGED`), writes exactly that snapshot's pairs, then admits that image and no other
(``admit_running(expect_image=...)``)."""
import hashlib
import json
import logging
from dataclasses import dataclass, field

from bdh_sdk import appliance_contracts as ac

log = logging.getLogger(__name__)

NOTHING, CHANGED, REFUSED, BUSY = "nothing", "changed", "refused", "busy"
UNNAMED = "Unnamed control"


@dataclass
class Row:
    """One line under a type: what changes, in plain words (never an id)."""

    title: str
    line: str
    guest: bool  # gives guests something
    new_control: bool
    text: str  # the change as admission logs it (audit, CLI)


@dataclass
class Item:
    cid: str
    title: str
    base: str  # the base type's title
    new: bool  # first declaration of this type
    dropped: bool = False
    rows: list = field(default_factory=list)


@dataclass
class Snapshot:
    app_id: str
    image: str
    publisher: str
    version: str
    items: list
    review: list  # [(contract id, [changes])], admission's strings
    writes: list  # [(contract id, schema digest, schema dict or None for a drop)]: what an approval writes
    refused: str = ""  # admission's reason (logged, never shown)
    refused_title: str = ""
    had_approved: bool = False  # an admitted build exists (keeps working)
    held: bool = False

    @property
    def pending(self):
        return self.held and bool(self.review) and not self.refused

    @property
    def token(self):
        from . import registry

        body = [registry._image_key(self.image), self.publisher or "",
                sorted([cid, digest] for cid, digest, _ in self.writes),
                [[cid, list(ch)] for cid, ch in self.review], bool(self.refused)]
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:40]

    @property
    def summary(self):
        """'8 new controls · 3 guests can use' (and other changes, counted)."""
        rows = [r for i in self.items for r in i.rows]
        new = [r for r in rows if r.new_control]
        other = len(rows) - len(new)
        parts = []
        if new:
            parts.append(f"{len(new)} new control{'s' if len(new) != 1 else ''}")
            g = sum(r.guest for r in new)
            if g:
                parts.append(f"{g} guest{'s' if g != 1 else ''} can use")
        if other:
            parts.append(f"{other} other change{'s' if other != 1 else ''}")
        return " · ".join(parts)


# -- plain words ---------------------------------------------------------------------------------------

_WINDOW = {1: "a second", 60: "a minute", 3600: "an hour", 86400: "a day"}
_WHO = {"guest": "Guests", "admin": "Admins", "hub": "Automations", "cap": "Everyone together"}


def _num(v):
    if v is None:
        return "?"
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def _rate(rate):
    """'10 a day', or None for no limit."""
    if not rate:
        return None
    try:
        n, w = ac.parse_rate(rate)
    except ValueError:
        return None
    return f"{n} {_WINDOW.get(w, f'per {w} s')}"


def _rate_line(prefix, old, new):
    o, n = _rate(old), _rate(new)
    head = f"{prefix}: " if prefix else ""
    if n is None:
        return f"{head}no limit (was up to {o})" if o else f"{head}no limit"
    was = o
    if o and n and o.split(" ", 1)[1] == n.split(" ", 1)[1]:
        was = o.split(" ", 1)[0]
    return f"{head}up to {n} (was {was})" if was else f"{head}up to {n} (was no limit)"


def _secs(s):
    s = int(s or 0)
    if s <= 0:
        return None
    if s % 3600 == 0:
        return f"{s // 3600} h"
    if s % 60 == 0:
        return f"{s // 60} min"
    return f"{s} s"


def _label(app_id, name, c):
    if c is not None and c.label:
        return c.label
    log.warning("appliance types: %s control %s has no title; shown as %r", app_id, name, UNNAMED)
    return UNNAMED


def _values(vals):
    vals = list(vals or ())
    return ", ".join(vals[:6]) + (f" +{len(vals) - 6} more" if len(vals) > 6 else "")


def _find(ctxs, name):
    for old, new in ctxs:
        n = getattr(new, "controls", {}).get(name) if new is not None else None
        o = getattr(old, "controls", {}).get(name) if old is not None else None
        if n is not None:
            return o, n
    return None, None


def _caps(c):
    from . import registry

    caps = registry._appliance_caps(c) if c is not None else []
    if not caps and c is not None and (c.rate or {}).get("appliance_cap"):
        caps = [c.rate["appliance_cap"]]
    return caps


def describe(app_id, text, ctxs, type_title):
    """The :class:`Row` for one change string admission produced. ``ctxs``: (old, new) contract pairs to
    look values up in, the raw declarations first, then the effective ones (base merged)."""
    if text.startswith("new control "):
        name = text[len("new control "):]
        _, n = _find(ctxs, name)
        guest = bool(n is not None and n.guest)
        return Row(_label(app_id, name, n), f"New control · {'Guests can use it' if guest else 'Admins only'}",
                   guest, True, text)
    if text == "sensitivity lowered":
        return Row("Privacy", "Normal (was sensitive)", False, False, text)
    if text == "appliance cap loosened":
        raw_old, raw_new = ctxs[0]
        ro = (getattr(raw_old, "rate", None) or {}).get("appliance_cap")
        rn = (getattr(raw_new, "rate", None) or {}).get("appliance_cap")
        if raw_old is not None and ro != rn:
            line = _rate_line("", ro, rn)
        else:  # only the merged contract loosens (base and extension caps together)
            old, new = next(((o, n) for o, n in reversed(ctxs) if o is not None), (None, None))
            oc, nc = _caps(old), _caps(new)
            if nc:
                line = "up to " + " and ".join(_rate(c) or c for c in nc) + \
                       (f" (was {' and '.join(_rate(c) or c for c in oc)})" if oc else "")
            else:
                line = f"no limit (was up to {' and '.join(_rate(c) or c for c in oc)})" if oc else "no limit"
        return Row("Limit per appliance", line[:1].upper() + line[1:], False, False, text)
    if text == "no contract":
        return Row(type_title, f"Its appliances would have no rules (was {type_title})", False, False, text)
    if text.startswith("dropped: follows "):
        base = ac.BASE.get(text[len("dropped: follows "):])
        return Row(type_title, f"Removed · its appliances go back to {base.title if base else 'their base type'}",
                   False, False, text)
    name, _, what = text.partition(": ")
    o, n = _find(ctxs, name)
    title = _label(app_id, name, n)
    guest = bool(n is not None and n.guest)
    unit = f" {n.unit}" if n is not None and n.unit else ""
    if what in ("range widened", "range narrowed") and n is not None:
        was = f"{_num(o.min)}–{_num(o.max)}" if o is not None else "?"
        return Row(title, f"Range {_num(n.min)}–{_num(n.max)}{unit} (was {was})", guest, False, text)
    if what == "more values" and n is not None:
        return Row(title, f"Choices {_values(n.values)} (was {_values(getattr(o, 'values', ()))})", guest, False,
                   text)
    if what == "guests allowed":
        return Row(title, "Guests can use it (was admins only)", True, False, text)
    if what == "screen confirmation removed":
        return Row(title, "No confirm step (was confirm on screen)", guest, False, text)
    if what.startswith("rate ") and what.endswith(" loosened"):
        k = what[len("rate "):-len(" loosened")]
        old = (o.rate or {}).get(k) if o is not None else None
        new = (n.rate or {}).get(k) if n is not None else None
        return Row(title, _rate_line(_WHO.get(k, "Limit"), old, new), guest or k == "guest", False, text)
    if what == "cooldown shortened":
        old = _secs((o.rate or {}).get("min_interval_s")) if o is not None else None
        new = _secs((n.rate or {}).get("min_interval_s")) if n is not None else None
        line = f"Can repeat after {new}" if new else "Can repeat right away"
        return Row(title, f"{line} (was after {old})" if old else line, guest, False, text)
    if what == "external-change alert removed":
        return Row(title, "No alert when it's changed outside the hub (was an alert)", guest, False, text)
    if what == "fields changed":
        nf, of = len(getattr(n, "fields", None) or {}), len(getattr(o, "fields", None) or {})
        line = f"Takes {nf} settings (was {of})" if nf != of else "Takes different settings"
        return Row(title, line, guest, False, text)
    log.warning("appliance types: %s: no plain wording for change %r", app_id, text)
    return Row(title if n is not None else type_title, "Changed", guest, False, text)


# -- the snapshot --------------------------------------------------------------------------------------

def _publisher(row, image, data=None):
    """The publisher :func:`bindings.admit_running` would admit ``image`` with: the admitted one, the
    staged one, else the catalog listing's (``row.publisher`` when the catalog can't say; that hold isn't
    a contract hold and admit_running reports it)."""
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


def snapshot(row, data=None):
    """The :class:`Snapshot` of the build ``row`` runs (its verified manifest), or None when it isn't a
    container with one. Read only; never raises for a bad declaration (that is a refusal)."""
    from broker.services import _same_build

    from . import registry

    if row is None or not row.is_container or not row.manifest_image:
        return None
    app_id, image = row.app_id, row.manifest_image
    held = not _same_build(image, row.admitted_image)
    publisher = _publisher(row, image, data)
    snap = Snapshot(app_id, image, publisher, row.version or "", [], [], [], held=held,
                    had_approved=bool(row.admitted_image))
    try:
        declared = registry.declared(app_id, row.manifest, publisher)
    except registry.RegistryError as exc:
        declared = None
        snap.refused = str(exc) if held else ""
    if held and declared is not None:
        verdict = registry.admission(app_id, image, row.manifest, publisher)
        if not verdict.ok and verdict.review:
            snap.review = [(cid, list(ch)) for cid, ch in verdict.review]
        elif not verdict.ok:
            snap.refused = verdict.reason
    waiting = dict(snap.review)
    key = registry._image_key(image)
    from .models import ContractApproval

    approved = set(ContractApproval.objects.filter(image_digest=key).values_list("schema_digest", flat=True))
    for d in declared or ():
        c = d.contract
        prior = registry.stored(c.id) or registry._last_approved(c.id)
        base = ac.BASE.get(c.extends)
        before = registry.last_admitted(row, c.id)
        ctxs = [(prior, c), (registry._effective(before) if before else None, registry._effective(c))]
        item = Item(c.id, c.title, base.title if base else "", new=prior is None)
        item.rows = sorted((describe(app_id, ch, ctxs, c.title) for ch in waiting.pop(c.id, ())),
                           key=lambda r: not r.guest)
        snap.items.append(item)
        if held and d.digest not in approved:
            snap.writes.append((c.id, d.digest, c.to_dict()))
    for cid, changes in waiting.items():  # a type the new build drops (its appliances follow their base type)
        old = registry.last_admitted(row, cid) or registry.stored(cid)
        title = old.title if old is not None else "A type it added"
        base = ac.BASE.get(old.extends) if old is not None else None
        ctxs = [(registry._effective(old) if old else None, base)]
        item = Item(cid, title, base.title if base else "", new=False, dropped=True)
        item.rows = sorted((describe(app_id, ch, ctxs, title) for ch in changes), key=lambda r: not r.guest)
        snap.items.append(item)
        digest = registry._drop_digest(cid)
        if digest not in approved:
            snap.writes.append((cid, digest, None))
    if snap.refused:
        cid = snap.refused.partition(":")[0]
        known = {i.cid: i.title for i in snap.items}
        stored = registry.stored(cid) if ac.is_extension_id(cid) else None
        snap.refused_title = known.get(cid) or (stored.title if stored is not None else "")
        log.warning("%s: build %s can't be approved: %s", app_id, image[-19:], snap.refused)
    return snap


# -- the approval --------------------------------------------------------------------------------------

def _locked_row(pk):
    """The install row, locked for the rest of the transaction (a manifest write waits for it)."""
    from broker.models import AppInstall

    return AppInstall.objects.select_for_update().filter(pk=pk).first()


def approve(install, by, seen=None, via="", expect_image=None):
    """An admin approves the appliance types holding the build ``install`` runs, then that build is
    admitted (no reinstall).

    ``seen``: the :attr:`Snapshot.token` the admin was shown (the Manage page). ``expect_image``: the build
    the caller means (``app_install`` passes its install's result). Under the app's lease and the install
    row's lock the hold is read again; unless it is still exactly that, nothing is approved
    (:data:`CHANGED`). Returns ``(snapshot, outcome)``: :data:`NOTHING`, :data:`CHANGED`, :data:`REFUSED`
    (no approval clears it), :data:`BUSY` (another operation holds the app; nothing approved), or what
    ``admit_running`` returned (``"admitted"``, ``HELD`` for a reason that isn't its types, ``MISMATCH``
    when another build runs by then: approved what was shown, nothing admitted)."""
    from django.db import transaction

    from broker import leases
    from broker.models import AuditEntry
    from broker.services import _same_build

    from . import bindings, registry

    try:
        with leases.held(install.app_id, "approve"):
            with transaction.atomic():
                row = _locked_row(install.pk)
                if row is None:
                    return None, NOTHING
                if expect_image is not None and not _same_build(row.manifest_image, expect_image):
                    return snapshot(row), CHANGED
                snap = snapshot(row)
                if snap is None or not snap.held or (not snap.review and not snap.refused):
                    return snap, NOTHING
                if seen is not None and seen != snap.token:
                    return snap, CHANGED
                if snap.refused:
                    return snap, REFUSED
                registry.approve_exact(row.app_id, snap.image, snap.writes, by)
                who = getattr(by, "get_username", lambda: "")() or via or "an admin"
                what = "; ".join(f"{cid} ({', '.join(ch)})" for cid, ch in snap.review)
                AuditEntry.record(row.app_id, "apps.approve_types", True,
                                  f"{snap.image[-19:]}: {what}; by {who}"[:300])
            return snap, bindings.admit_running(row, expect_image=snap.image)
    except leases.Busy:
        return None, BUSY
