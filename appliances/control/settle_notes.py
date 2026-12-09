"""What a connector build changes in how its controls' results settle (M5 H2 §13.5, copy §13.6).

A settle rule (class and observe rule) is not part of the authority digest: a build that changes it alone
is admitted without a prompt. So the change is shown:

- on the approval card, a line per control whose class changed, when the build needs approval anyway;
- otherwise, as one muted note under the connector in Settings → Connectors (:class:`~appliances.models.
  SettleNote`), dismissible, replaced by the next build.

The weaker direction (now confirmed by the app, no longer checked by the hub) is always listed first.
"""
from .common import NO_SENSOR, SettleClassError, freeze_rule, settle_class

TO_APP, TO_HUB, RULE = "to_app", "to_hub", "rule"
#: Order: the weaker direction first, then the reverse, then rule-only changes.
ORDER = (TO_APP, TO_HUB, RULE)

CARD_LINES = {TO_APP: "Result confirmed by the app (was checked by the hub)",
              TO_HUB: "Result checked by the hub (was confirmed by the app)"}
NOTE_TAILS = {TO_APP: "results are now confirmed by the app instead of checked by the hub.",
              TO_HUB: "results are now checked by the hub instead of confirmed by the app.",
              RULE: "the hub now checks the result differently."}


def _rules(contract):
    """``{control: (label, class, rule)}`` for every control that has a settle class."""
    out = {}
    for name, ctl in ((contract.controls or {}).items() if contract is not None else ()):
        try:
            out[name] = (ctl.label or name, settle_class(ctl), freeze_rule(ctl))
        except SettleClassError:
            continue  # validation refuses such a build; never counted as a change here
    return out


def changes(before, after):
    """The settle changes from contract ``before`` to ``after``, for controls in both:
    ``[{"control", "label", "kind"}]`` in :data:`ORDER`, then by label."""
    old, new = _rules(before), _rules(after)
    out = []
    for name in sorted(set(old) & set(new)):
        (_l, oc, orule), (label, nc, nrule) = old[name], new[name]
        if oc != NO_SENSOR and nc == NO_SENSOR:
            kind = TO_APP
        elif oc == NO_SENSOR and nc != NO_SENSOR:
            kind = TO_HUB
        elif oc != nc or orule != nrule:
            kind = RULE
        else:
            continue
        out.append({"control": name, "label": label, "kind": kind})
    out.sort(key=lambda c: (ORDER.index(c["kind"]), c["label"].lower(), c["control"]))
    return out


def card_line(kind):
    """The approval card's line for one control's change, or None (a rule-only change shows no line)."""
    return CARD_LINES.get(kind)


def note_text(version, items):
    """The Connectors note: "Updated to vX. <Controls>: results are now …" with each kind as one sentence,
    weaker direction first. Control labels via ``nouns.join_names`` (at most 3, then "and N more")."""
    from .nouns import join_names

    if not items:
        return ""
    v = (version or "").strip()
    head = f"Updated to {v if v.startswith('v') else 'v' + v}." if v else "Updated."
    parts = [head]
    for kind in ORDER:
        labels = [c.get("label") or c.get("control") for c in items if c.get("kind") == kind]
        if labels:
            joined = join_names(labels)
            parts.append(f"{joined}: {NOTE_TAILS[kind]}")
    return " ".join(parts)


def effective_by_binding(install):
    """``{contract id: effective contract}`` for each extension ``install``'s active bindings follow, as
    its admitted build declares it now (None when it has no admitted approved declaration: then its
    appliances follow their base type)."""
    from bdh_sdk import appliance_contracts as ac

    from .. import registry
    from ..models import Binding

    out = {}
    for b in Binding.objects.filter(install_id=install.pk, until__isnull=True).select_related("appliance"):
        if not ac.is_extension_id(b.contract) or b.contract in out:
            continue
        ext = registry.last_admitted(install, b.contract)
        out[b.contract] = registry._effective(ext) if ext is not None else ac.BASE.get(b.appliance.type)
    return out


def record(install, before, after, version, image, now):
    """Admission's note (in its transaction): the changes between ``before`` and ``after``
    (:func:`effective_by_binding` around the admit), or none; the previous note is replaced either way."""
    from ..models import SettleNote

    items = []
    for cid in sorted(set(before) | set(after)):
        items += changes(before.get(cid), after.get(cid))
    items.sort(key=lambda c: (ORDER.index(c["kind"]), c["label"].lower(), c["control"]))
    SettleNote.objects.filter(install_id=install.pk).delete()
    if items:
        SettleNote.objects.create(install_id=install.pk, image=image or "", version=(version or "")[:40],
                                  changes=items, created=now)
    return items


def live(install_id):
    """The note to show under ``install_id``'s header, or None (none, or dismissed)."""
    from ..models import SettleNote

    return SettleNote.objects.filter(install_id=install_id, dismissed_at__isnull=True).first()
