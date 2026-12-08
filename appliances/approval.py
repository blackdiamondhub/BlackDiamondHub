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


NEW, CHANGED_CONTROL, OTHER = "new", "changed", "other"


@dataclass
class Row:
    """One row under a type: one control (every change to it, a line each, the most widening first) or
    one other change, in plain words (never an id)."""

    title: str
    lines: list
    amber: bool  # widens what guests get (or lifts the rules): the icon is amber
    kind: str  # NEW, CHANGED_CONTROL or OTHER
    guest_use: bool  # a control guests can use
    texts: list  # the changes as admission logs them (audit, CLI)
    key: tuple = ()
    rank: int = 9  # lower: more widening (first)


def _merge(rows):
    """One row per control: its changes as lines, most widening first; amber when any line is."""
    out = {}
    for r in sorted(rows, key=lambda r: r.rank):
        got = out.get(r.key)
        if got is None:
            out[r.key] = Row(r.title, list(r.lines), r.amber, r.kind, r.guest_use, list(r.texts), r.key, r.rank)
            continue
        got.lines += r.lines
        got.texts += r.texts
        got.amber = got.amber or r.amber
        got.guest_use = got.guest_use or r.guest_use
        if r.kind == NEW:
            got.kind = NEW
    return sorted(out.values(), key=lambda r: (not r.amber, r.rank))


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
    #: M5 H2 §2.3: the live execute approvals of this app's appliances this build carries forward, each
    #: ``(appliance pk, approval pk, binding pk, old digest, new digest, old controls, new controls)``.
    carry: tuple = ()

    @property
    def pending(self):
        return self.held and bool(self.review) and not self.refused

    @property
    def token(self):
        from . import registry

        body = [registry._image_key(self.image), self.publisher or "",
                sorted([cid, digest] for cid, digest, _ in self.writes),
                [[cid, list(ch)] for cid, ch in self.review], bool(self.refused),
                [[a, ap_, b, od, nd, list(oc), list(nc)] for a, ap_, b, od, nd, oc, nc in self.carry]]
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:40]

    @property
    def summary(self):
        """'1 new control · 2 changed controls · 1 guest can use · 1 other change': rows counted, zero parts
        left out; guests count the controls they can use."""
        rows = [r for i in self.items for r in i.rows]
        new = sum(r.kind == NEW for r in rows)
        changed = sum(r.kind == CHANGED_CONTROL for r in rows)
        other = sum(r.kind == OTHER for r in rows)
        guests = sum(r.guest_use for r in rows if r.kind != OTHER)
        parts = []
        if new:
            parts.append(f"{new} new control{'s' if new != 1 else ''}")
        if changed:
            parts.append(f"{changed} changed control{'s' if changed != 1 else ''}")
        if guests:
            parts.append(f"{guests} guest{'s' if guests != 1 else ''} can use")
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
    """A one-line :class:`Row` for one change string admission produced (:func:`_merge` joins a control's
    rows). ``ctxs``: (old, new) contract pairs to look values up in, the raw declarations first, then the
    effective ones (base merged)."""
    def other(title, line, rank, amber=False):
        return Row(title, [line], amber, OTHER, False, [text], ("other", text), rank)

    if text.startswith("new control "):
        name = text[len("new control "):]
        _, n = _find(ctxs, name)
        guest = bool(n is not None and n.guest)
        return Row(_label(app_id, name, n), [f"New control · {'Guests can use it' if guest else 'Admins only'}"],
                   guest, NEW, guest, [text], ("control", name), 0)
    if text == "sensitivity lowered":
        return other("Privacy", "Not marked private (was private)", 5)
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
        return other("Limit per appliance", line[:1].upper() + line[1:], 4)
    if text == "no contract":
        return other(type_title, f"No limits on what it can do (was {type_title} rules)", 0, amber=True)
    if text.startswith("dropped: follows "):
        base = ac.BASE.get(text[len("dropped: follows "):])
        return other(type_title, f"Removed · its appliances go back to {base.title if base else 'their base type'}",
                     1, amber=True)
    name, _, what = text.partition(": ")
    o, n = _find(ctxs, name)
    if n is None and o is None:
        log.warning("appliance types: %s: no plain wording for change %r", app_id, text)
        return other("Other change", "Details can't be shown here.", 9)
    title = _label(app_id, name, n)
    guest = bool(n is not None and n.guest)

    def ctl(line, rank, amber=guest):
        return Row(title, [line], amber, CHANGED_CONTROL, guest, [text], ("control", name), rank)

    unit = f" {n.unit}" if n is not None and n.unit else ""
    if what in ("range widened", "range narrowed") and n is not None:
        was = f"{_num(o.min)}–{_num(o.max)}" if o is not None else "?"
        return ctl(f"Range {_num(n.min)}–{_num(n.max)}{unit} (was {was})", 6)
    if what == "more values" and n is not None:
        return ctl(f"Choices {_values(n.values)} (was {_values(getattr(o, 'values', ()))})", 6)
    if what == "guests allowed":
        return ctl("Guests can use it (was admins only)", 1, amber=True)
    if what == "screen confirmation removed":
        return ctl("No confirm step (was confirm first)", 3)
    if what.startswith("rate ") and what.endswith(" loosened"):
        k = what[len("rate "):-len(" loosened")]
        old = (o.rate or {}).get(k) if o is not None else None
        new = (n.rate or {}).get(k) if n is not None else None
        return ctl(_rate_line(_WHO.get(k, "Limit"), old, new), 2 if k == "guest" else 4,
                   amber=guest or k == "guest")
    if what == "cooldown shortened":
        old = _secs((o.rate or {}).get("min_interval_s")) if o is not None else None
        new = _secs((n.rate or {}).get("min_interval_s")) if n is not None else None
        line = f"Can repeat after {new}" if new else "Can repeat right away"
        return ctl(f"{line} (was after {old})" if old else line, 5)
    if what == "external-change alert removed":
        return ctl("No alert when it's changed outside the hub (was an alert)", 7)
    if what == "fields changed":
        nf, of = len(getattr(n, "fields", None) or {}), len(getattr(o, "fields", None) or {})
        return ctl(f"Takes {nf} settings (was {of})" if nf != of else "Takes different settings", 6)
    log.warning("appliance types: %s: no plain wording for change %r", app_id, text)
    return Row("Other change", ["Details can't be shown here."], False, OTHER, False, [text], ("other", text), 9)

# -- the snapshot --------------------------------------------------------------------------------------

def _settle_rows(app_id, before, after):
    """§13.5(a): a line per control whose settle class this build changes ("Result confirmed by the app
    (was checked by the hub)" or the reverse). Not an authority change: shown, never asked about."""
    from .control import settle_notes

    out = []
    for ch in settle_notes.changes(before, after):
        line = settle_notes.card_line(ch["kind"])
        if line is None:
            continue
        n = (after.controls or {}).get(ch["control"]) if after is not None else None
        rank = 8 if ch["kind"] == settle_notes.TO_APP else 9
        out.append(Row(_label(app_id, ch["control"], n), [line], False, CHANGED_CONTROL,
                       bool(n is not None and n.guest), [f"{ch['control']}: settle {ch['kind']}"],
                       ("control", ch["control"]), rank))
    return out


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


def _carry(row, declared):
    """The live execute approvals of ``row``'s appliances that are ``ok`` against the admitted build and
    whose authority this build changes (M5 H2 §2.3), sorted by appliance. Revoked, stale (``renew``),
    in-hub and other apps' approvals are never in it."""
    from . import registry
    from .control import policy
    from .control.common import EXECUTE, authority_digest, control_names
    from .models import Binding

    new_by_id = {d.contract.id: registry._effective(d.contract) for d in declared or ()}
    out = []
    for b in (Binding.objects.filter(install_id=row.pk, until__isnull=True).select_related("appliance")
              .order_by("appliance_id")):
        a = policy.live_approval(b.appliance_id)
        if a is None or a.transport != EXECUTE or not policy.execute_approval_ok(a, b.appliance_id, b.pk):
            continue
        new = new_by_id.get(b.contract) if ac.is_extension_id(b.contract) else None
        if new is None:
            new = ac.BASE.get(b.appliance.type)  # a base type, or an extension this build drops
        digest, names = authority_digest(new), tuple(control_names(new))
        if digest == a.spec_digest and names == tuple(a.controls or ()):
            continue
        out.append((b.appliance_id, a.pk, b.pk, a.spec_digest, digest, tuple(a.controls or ()), names))
    return tuple(out)


def carried_names(snap):
    """``(names, total)`` of the appliances ``snap`` carries forward, in the card's order (names only)."""
    from .models import Appliance

    pks = [c[0] for c in (snap.carry if snap is not None else ())]
    names = dict(Appliance.objects.filter(pk__in=pks).values_list("pk", "name"))
    return [(names.get(pk) or "").strip() for pk in pks], len(pks)


def carry_forward(snap, who, now=None):
    """In admission's transaction (``bindings.admit_running(approval=...)``), under the identity and
    appliance locks: move each carried approval to the new authority with a conditional UPDATE. Returns
    False (the caller rolls everything back) when any of them changed since the snapshot."""
    from django.utils import timezone

    from broker.models import AuditEntry

    from .models import ControlApproval

    now = now or timezone.now()
    for appliance_pk, approval_pk, binding_pk, old, new, _oc, names in snap.carry:
        if not ControlApproval.objects.filter(pk=approval_pk, appliance_id=appliance_pk, revoked_at__isnull=True,
                                              binding_id=binding_pk, spec_digest=old).update(
                spec_digest=new, controls=list(names)):
            return False
        AuditEntry.record(snap.app_id, "appliances.control_carried", True,
                          f"appliance {appliance_pk}: Allow control kept under build {snap.image[-19:]}; by {who}"[:300])
    return True


def snapshot(row, data=None, publisher=None):
    """The :class:`Snapshot` of the build ``row`` runs (its verified manifest), or None when it isn't a
    container with one. Read only; never raises for a bad declaration (that is a refusal). ``publisher``:
    the one admission settled on already (no catalog lookup: admission calls this under its locks)."""
    from broker.services import _same_build

    from . import registry

    if row is None or not row.is_container or not row.manifest_image:
        return None
    app_id, image = row.app_id, row.manifest_image
    held = not _same_build(image, row.admitted_image)
    publisher = publisher if publisher is not None else _publisher(row, image, data)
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
        rows = [describe(app_id, ch, ctxs, c.title) for ch in waiting.pop(c.id, ())]
        if held and before is not None:
            rows += _settle_rows(app_id, registry._effective(before), registry._effective(c))
        item.rows = _merge(rows)
        snap.items.append(item)
        if held and d.digest not in approved:
            snap.writes.append((c.id, d.digest, c.to_dict()))
    for cid, changes in waiting.items():  # a type the new build drops (its appliances follow their base type)
        old = registry.last_admitted(row, cid) or registry.stored(cid)
        title = old.title if old is not None else "A type it added"
        base = ac.BASE.get(old.extends) if old is not None else None
        ctxs = [(registry._effective(old) if old else None, base)]
        item = Item(cid, title, base.title if base else "", new=False, dropped=True)
        item.rows = _merge(describe(app_id, ch, ctxs, title) for ch in changes)
        snap.items.append(item)
        digest = registry._drop_digest(cid)
        if digest not in approved:
            snap.writes.append((cid, digest, None))
    if held and declared is not None and not snap.refused:
        snap.carry = _carry(row, declared)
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
    from broker.services import _same_build

    from . import bindings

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
            # M5 H2 §2.3: nothing is written here. Admission re-reads the snapshot under its locks and, in
            # its one transaction, approves exactly these pairs, admits this build and carries the
            # approvals forward, or commits nothing (HELD, MISMATCH, CHANGED).
            return snap, bindings.admit_running(row, expect_image=snap.image, approval=snap, by=by, via=via)
    except leases.Busy:
        return None, BUSY
