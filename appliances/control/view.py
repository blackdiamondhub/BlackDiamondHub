"""``appliances.view`` (M8 plan §2.2): everything the Appliances app shows, in one projection.

Who is asking decides what comes back (plan §2.1):

- no ticket: the app itself, capped when the app is guest-usable (as PR2's ``state``);
- a ``read`` ticket (with the visitor's ``vid``): that guest or admin, re-checked on every use
  (:func:`principals.check`). A guest always gets the guest-safe projection; an admin lifts the app-level cap;
- a ``status`` ticket (the hub's tile pull): the role pulled. An admin status lifts the cap, never ``detail``.

``detail`` (identity, events, deliveries, binding history) needs an admin ``read`` ticket.

A ticket never adds a grant: each appliance, control, incident and History flag goes through
:func:`access.visible` with the principal. The answer is one snapshot: ``ViewRev`` is read first, in a
REPEATABLE READ transaction on Postgres, and the caller's install (grants, guest cap, token), its ticket's
session, the guest list, the site's units and time zone are all read in that same snapshot, so the
projection holds every change up to its ``rev``. Nothing in it waits on a device: link states are asked
before it, all at once, with one deadline.

The guest-safe projection applies to a guest, and to the app itself (no ticket) whenever the app-level guest
cap applies: ``role`` still says ``"app"``, but what comes back is what a guest would get. A pending
command's receipt (its id and value) goes only to the install, at the generation, that submitted it.
"""
from contextlib import contextmanager

from django.db import connection, transaction
from django.utils import timezone

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap

from ..models import FAILED, LIVE_STATES, OPEN, PENDING, Appliance, Delivery, Incident, Mapping, ViewRev
from . import access, principals, results
from .access import ADMIN_P, GUEST_P
from .common import contract_of

#: What a guest reads instead of the real headline (which can name people, codes and costs).
GUEST_HEADLINES = {ap.GOOD: "Working normally.", ap.CHECK: "Needs attention.", ap.PROBLEM: "Needs attention.",
                   ap.CRITICAL: "Needs attention.", ap.UNKNOWN: "Offline."}
#: Connector states a guest may see a card in (anything else isn't set up for them).
GUEST_CONNECTOR_STATES = ("bound", "stopped")
#: Plain words for event kinds (``recent_events``). Never the payload: it can carry codes and values.
EVENT_LABELS = {"defrost_start": "Defrost started", "defrost_end": "Defrost finished",
                "mode_changed": "Mode changed at the device", "fault": "Fault reported",
                "fault_cleared": "Fault cleared", "restart": "Restarted"}
#: Test seam: a barrier between the ``rev`` read and the projection (plan §2.2, M9).
_after_rev = None


def _err(code, message):
    from broker.rpc import OpError

    return OpError(code, message)


def _epoch(dt):
    return dt.timestamp() if dt is not None else None


# -- the principal -----------------------------------------------------------------------------------

class Principal:
    """``cls``: None (the app itself), ``"guest"`` or ``"admin"``. ``detail``: an admin read ticket."""

    def __init__(self, cls=None, detail=False):
        self.cls, self.detail = cls, detail


def principal(install, payload, generation, tile=True):
    """Who the call is for, from its ``ticket`` and ``vid``; ``bad_ticket`` for any ticket that doesn't stand.
    ``tile``: whether the hub's tile-pull ticket (``tickets.verify_status``) is accepted too."""
    from broker import tickets

    ticket = payload.get("ticket")
    if ticket is None:
        return Principal()
    if not isinstance(ticket, str):
        raise _err("invalid", "ticket must be a string")
    fence = {"app_id": install.app_id, "install_pk": install.pk, "generation": generation}
    try:
        claim = tickets.verify_read(ticket, vid=payload.get("vid"), **fence)
    except tickets.BadTicket:
        claim = None
    if claim is not None:
        try:
            principals.check(claim.sk, claim.uid, claim.cls)
        except principals.Gone:
            raise _err("bad_ticket", "the ticket doesn't stand") from None
        return Principal(claim.cls, detail=claim.cls == ADMIN_P)
    if not tile:
        raise _err("bad_ticket", "the ticket doesn't stand")
    try:
        claim = tickets.verify_status(ticket, **fence)
    except tickets.BadTicket:
        raise _err("bad_ticket", "the ticket doesn't stand") from None
    return Principal(claim.cls)


# -- the snapshot ------------------------------------------------------------------------------------

@contextmanager
def snapshot():
    """One transaction; REPEATABLE READ on Postgres when it is the outermost one (the level must be set
    before its first statement). SQLite is serialisable already."""
    outer = not connection.in_atomic_block
    with transaction.atomic():
        if outer and connection.vendor == "postgresql":
            with connection.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield


def rev():
    row = ViewRev.objects.filter(pk=1).values_list("rev", flat=True).first()
    return int(row or 0)


# -- pieces --------------------------------------------------------------------------------------------

def _base(contract):
    return contracts.BASE.get(contract.extends) if contract is not None and contract.extends else None


def sensor_defs(contract):
    """An extension's own sensors ``{name: {kind, unit, label?}}``: the app knows the base ones."""
    base = _base(contract)
    if base is None:
        return {}
    out = {}
    for name, sd in contract.sensors.items():
        if name in base.sensors:
            continue
        d = {"kind": sd.kind, "unit": sd.unit or ""}
        label = getattr(sd, "label", "")
        if label:
            d["label"] = label
        out[name] = d
    return out


def _values(appliance, contract):
    sensors = contract.sensors if contract is not None else {}
    out = {}
    for row in appliance.values.all():
        sd = sensors.get(row.sensor)
        d = {"value": row.value, "at": _epoch(row.observed_at), "source": row.source,
             "unit": (sd.unit if sd is not None else "") or ""}
        label = getattr(sd, "label", "") if sd is not None else ""
        if label:
            d["label"] = label
        out[row.sensor] = d
    return out


def _connector(appliance, binding, mapping):
    from broker.names import install_name, name_for

    from .. import bindings

    if binding is None:
        ended = bindings.last(appliance)
        return {"state": "none", "since": _epoch(ended.until) if ended is not None and ended.until else None}
    install = binding.install
    title = install_name(install) if install is not None else name_for(binding.app_id)
    if mapping is not None and mapping.last_error:
        return {"state": "mapping_error", "title": title, "mapping_error": mapping.last_error}
    if mapping is not None and not mapping.approved:
        return {"state": "not_set_up", "title": title}
    if install is None or not install.enabled:
        return {"state": "stopped", "title": title}
    return {"state": "bound", "title": title, "since": _epoch(binding.since)}


def described(appliance, name):
    """A dynamic enum's values as the connector describes them (``[{id, label, description?}]``), or None
    when the hub has no description (M5's registry stores them; until then a dynamic enum lists none)."""
    try:
        from appliances import registry
    except ImportError:
        return None
    fn = getattr(registry, "described_values", None)
    if fn is None:
        return None
    try:
        got = fn(appliance.key, name)
    except Exception:  # noqa: BLE001 - a broken description: no list, never a failed view
        return None
    return [v for v in (got or ()) if isinstance(v, dict) and isinstance(v.get("id"), str)]


def enum_values(appliance, name, ctl):
    """The effective values of an enum control (lead Q1(a)): a static list as declared, a dynamic one as
    described. Words: the connector's label, else the hub's mode words, else none (the app has its own).
    Known modes first, in the hub's order; custom ones after, in the device's order."""
    from .ui import MODE_LINES, MODE_ORDER

    if ctl.values == "dynamic":
        listed = described(appliance, name)
        if listed is None:
            return None
    else:
        listed = [{"id": v} for v in ctl.values]
    out = []
    for item in listed:
        v = item["id"]
        d = {"id": v}
        label = item.get("label") or results.MODE_WORDS.get(v)
        if label:
            d["label"] = label
        line = item.get("description") or MODE_LINES.get(v)
        if line:
            d["description"] = line
        out.append(d)
    rank = {v: i for i, v in enumerate(MODE_ORDER)}
    return sorted(out, key=lambda d: (0, rank[d["id"]]) if d["id"] in rank else (1, 0))


def _override(appliance, name):
    from .policy import live_override

    o = live_override(appliance.pk, name)
    if o is None:
        return None
    return {"id": o.pk, "control": name, "intent": o.value_intended, "reported": o.value_reported,
            "since": _epoch(o.since)}


class Ctx:
    """One view's facts, read once: the install re-read in the snapshot, the principal, the guest list,
    ``safe`` (the guest-safe projection applies: a guest, or the app itself while the guest cap applies),
    the caller's token generation, the link states and stay words asked before the snapshot."""

    def __init__(self, install, who, shares, safe, generation, now, links=None, stay=""):
        self.install, self.who, self.shares, self.safe = install, who, shares, safe
        self.token_gen, self.now, self.links, self.stay = generation, now, links or {}, stay
        self.seen, self.by_pk = None, {}


def _pending(ctx, cmd):
    """An open command on a control. Everyone who may see the control sees that one is pending (its state);
    the receipt (command id and value) only the install, at the generation, that submitted it, and never
    in the guest-safe projection (M8 r1 M4)."""
    from ..models import Command

    if not cmd or cmd.get("final"):
        return None
    out = {"state": cmd.get("state")}
    if not ctx.safe and cmd.get("command_id") and Command.objects.filter(
            pk=cmd["command_id"], install_id=ctx.install.pk, install_gen=ctx.token_gen).exists():
        out.update(command_id=cmd.get("command_id"), value=cmd.get("value"))
    return out


def controls(ctx, appliance, contract):
    """``(control_state, {name: control}, override, stay, force_text)`` for the controls ``ctx.who`` may
    command, or None when there are none (or no connector, or it's being removed)."""
    from . import rate, ui
    from .common import ADMIN

    install, who, shares, now = ctx.install, ctx.who, ctx.shares, ctx.now
    names = [n for n in contract.controls
             if access.visible(install, access.CONTROL, appliance, shares=shares, control=n, principal=who.cls)]
    if ctx.safe:
        names = [] if access.guest_control_forbidden(contract) else [n for n in names if contract.controls[n].guest]
    if not names:
        return None
    link = ctx.links.get(appliance.pk, (ui.NO_LINK, None))
    section = ui.section(appliance, now=now, link_fn=lambda _a, _role: link, stay=ctx.stay)
    if section is None:
        return None
    rows = {c["name"]: c for c in section["controls"]}
    ok = section["state"] == ui.OK
    out, override = {}, None
    for name in names:
        ctl, row = contract.controls[name], rows.get(name) or {}
        c = {"label": ctl.label or name, "type": ctl.type, "kind": ctl.kind, "unit": ctl.unit or "",
             "guest": bool(ctl.guest) and not access.guest_control_forbidden(contract),
             "current": row.get("reported")}
        if ctl.type in ("int", "num"):
            c.update(min=ctl.min, max=ctl.max, step=ctl.step, grid=row.get("grid"))
        if ctl.type == "enum":
            values = enum_values(appliance, name, ctl)
            if values is None:
                c["dynamic"] = True
            else:
                c["values"] = values
        c["pending"] = _pending(ctx, row.get("command"))
        if not ctx.safe:
            c["soft"] = ADMIN in (ctl.rate or {})
            c["budget"], c["cap"], c["cap_short"] = row.get("budget", ""), row.get("cap", ""), row.get("cap_short", "")
            c["next_allowed_at"] = None
            if ok:
                allowed, nxt = rate.class_quota(appliance.pk, name, ctl, ADMIN, now)
                c["next_allowed_at"] = None if allowed else _epoch(nxt)
            if ok and override is None:
                override = _override(appliance, name)
        out[name] = c
    if ctx.safe:
        return section["state"], out, None, "", ""
    return section["state"], out, override, section["stay"], section["force_text"]


# -- incidents -------------------------------------------------------------------------------------------

class Seen:
    """Memoised ``access.visible`` for one view (one snapshot, one principal)."""

    def __init__(self, install, who, shares):
        self.install, self.who, self.shares, self._memo = install, who, shares, {}

    def __call__(self, appliance, op=access.READ):
        k = (appliance.pk, op)
        if k not in self._memo:
            self._memo[k] = access.visible(self.install, op, appliance, shares=self.shares,
                                           principal=self.who.cls)
        return self._memo[k]


def incident_visible(incident, seen, appliances):
    """A standalone incident: read on its appliance. With live children: every one of them readable too.
    A hub-level incident: at least one live child, and all of them readable (plan §6.1)."""
    children = [c for c in incident.children.all() if c.state in LIVE_STATES]
    if incident.appliance_id is not None:
        own = appliances.get(incident.appliance_id)
        if own is None or not seen(own):
            return False
    elif not children:
        return False
    for child in children:
        a = appliances.get(child.appliance_id) if child.appliance_id is not None else None
        if a is None or not seen(a):
            return False
    return True


def incident(i, with_history):
    howto = i.howto if isinstance(i.howto, dict) else {}
    d = {"id": i.pk, "family": i.family, "severity": i.severity, "state": i.state,
         "headline": i.headline, "title": howto.get("title") or i.headline, "text": i.text,
         "steps": [str(s) for s in howto.get("steps") or ()], "hidden": i.hidden, "hidden_by": i.hidden_by,
         "opened_at": _epoch(i.opened_at), "acknowledged_at": _epoch(i.acknowledged_at),
         "ackable": i.state == OPEN and not i.hidden}
    if howto.get("url"):
        d["guide"] = {"title": howto.get("title") or "", "url": howto["url"]}
    if with_history:
        d["evidence"] = i.evidence or []
    return d


# -- detail (admin) ---------------------------------------------------------------------------------------

def _masked(value):
    value = str(value or "")
    return ("••••" + value[-4:]) if len(value) > 4 else "••••"


def detail(appliance):
    from .. import bindings, identity

    rows = []
    for f in identity.fields(appliance):
        if not f["value"]:
            continue
        rows.append({"name": f["name"], "label": f["label"],
                     "value": _masked(f["value"]) if f["masked"] else f["value"],
                     "source": f["source"], "edited": f["source"] == identity.STAFF, "masked": f["masked"]})
    events = []
    for e in (appliance.recent_events or [])[:10]:
        if not isinstance(e, dict):
            continue
        kind = str(e.get("kind") or "")
        at = e.get("at")
        events.append({"at": at if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
                       "label": EVENT_LABELS.get(kind) or kind.replace("_", " ").capitalize() or "Event",  # id-ok: an event kind, not an app id
                       "text": ""})
    undelivered = Delivery.objects.filter(incident__appliance=appliance, status__in=[PENDING, FAILED]) \
        .exclude(last_error="").count()
    history = [{"app_id": b.app_id, "since": _epoch(b.since), "until": _epoch(b.until), "ended": b.ended}
               for b in bindings.history(appliance)[:10]]
    return {"identity": rows, "recent_events": events, "undelivered": undelivered, "connector_history": history}


# -- the projection -----------------------------------------------------------------------------------

def appliance_view(ctx, a, with_detail):
    from .. import bindings

    seen, shares = ctx.seen, ctx.shares
    contract = contract_of(a)
    binding = bindings.active(a)
    mapping = Mapping.objects.filter(appliance_id=a.pk).first()
    history_access = seen(a, access.HISTORY)
    d = {"key": a.key, "type": a.type, "name": a.name,
         "sensitivity": (getattr(contract, "sensitivity", access.NORMAL) or access.NORMAL) if contract else access.NORMAL,
         "verdict": a.verdict, "headline": a.headline, "verdict_at": _epoch(a.verdict_at),
         "checked_at": _epoch(a.verdict_at), "source": (mapping.source if mapping is not None else "") or "connector",
         "removing": a.remove_requested_at is not None, "connector": _connector(a, binding, mapping),
         "guest_shared": access.guest_target(a, shares), "history_access": history_access,
         "values": _values(a, contract), "sensor_defs": sensor_defs(contract)}
    if contract is not None and contract.extends:
        d["extends"] = contract.extends
    live = (Incident.objects.filter(appliance_id=a.pk, state__in=LIVE_STATES)
            .prefetch_related("children").order_by("hidden", "-opened_at"))
    d["incidents"] = [incident(i, history_access) for i in live if incident_visible(i, seen, ctx.by_pk)]
    if contract is not None and contract.controls and not d["removing"]:
        got = controls(ctx, a, contract)
        if got is not None:
            d["control_state"], d["controls"], d["override"], d["stay"], d["force_text"] = got
    if with_detail:
        d.update(detail(a))
    return d


def guest_view(d):
    """The guest-safe projection of one appliance (plan §2.2 H2), or None when a guest doesn't see it."""
    if d["removing"] or d["connector"]["state"] not in GUEST_CONNECTOR_STATES:
        return None
    counts = {}
    for i in d["incidents"]:
        counts[i["severity"]] = counts.get(i["severity"], 0) + 1
    out = {"key": d["key"], "type": d["type"], "name": d["name"], "verdict": d["verdict"],
           "guest_headline": GUEST_HEADLINES.get(d["verdict"], "Working normally."),
           "values": d["values"], "sensor_defs": d["sensor_defs"], "incident_counts": counts,
           "connector": {"state": d["connector"]["state"]}, "source": d["source"], "guest_shared": True,
           "history_access": d["history_access"]}
    if "extends" in d:
        out["extends"] = d["extends"]
    if d.get("controls"):
        out["control_state"], out["controls"] = d["control_state"], d["controls"]
    return out


def guest_sees(appliance):
    """:func:`guest_view`'s own test, from the rows: not being removed, and its connector in a guest state."""
    from .. import bindings

    if appliance.remove_requested_at is not None:
        return False
    mapping = Mapping.objects.filter(appliance_id=appliance.pk).first()
    return _connector(appliance, bindings.active(appliance), mapping)["state"] in GUEST_CONNECTOR_STATES


def viewable(fresh, who, key):
    """Whether ``view`` with ``key`` answers this principal (``authorize``): the same tests as
    :func:`project`, in the caller's snapshot. ``fresh`` is the install re-read in it."""
    shares = access.shared_list()
    a = Appliance.objects.filter(key=key).first()
    if a is None or not access.visible(fresh, access.READ, a, shares=shares, principal=who.cls):
        return False
    safe = who.cls == GUEST_P or (who.cls is None and access.capped(fresh.app_id, shares))
    return not safe or (access.guest_target(a, shares) and guest_sees(a))


def found():
    """``[{connector, count}]``: appliances connectors found that aren't set up yet (F35). M5's registry
    keeps them; until it does, none."""
    try:
        from appliances import registry
    except ImportError:
        return []
    fn = getattr(registry, "found_counts", None)
    try:
        return list(fn()) if fn is not None else []
    except Exception:  # noqa: BLE001 - never a failed view
        return []


def _fresh(install):
    """``install`` re-read in the snapshot (M8 r1 M3): its grants, its guest cap and its token as they are in
    the same snapshot as ``rev``, never as the broker read them before. Gone, disabled, or a token it may
    no longer sign with: the same answer as any unknown token."""
    from broker import tokens
    from broker.models import AppInstall

    auth = getattr(install, "auth", None)
    row = AppInstall.objects.filter(pk=install.pk).first()
    if row is None or not row.enabled or not tokens.still_current(install.pk, auth, build=False):
        raise _err("not_found", "unknown or disabled app token")
    row.auth = auth
    return row


def _asked_before(install, now):
    """``(links, stay)``: the link state of every appliance ``install`` could command and the stay words,
    asked before the snapshot with one deadline for the lot (M8 r1 M5). An install that can't command
    anything asks nothing. Only a hint for the snapshot: what may be commanded is decided in it."""
    from . import ui

    pks = access.commandable(install.pk, access.perms(install))
    if not pks:
        return {}, ""
    pairs = [(a, ui.climate_role(Mapping.objects.filter(appliance_id=a.pk).first()))
             for a in Appliance.objects.filter(pk__in=pks, remove_requested_at__isnull=True).order_by("pk")]
    return ui.links(pairs), ui.stay_text(now)


#: Test seam: called after the caller's install was read and before the snapshot (M8 r1 M3).
_before_snapshot = None


def project(install, payload, generation, key=None, with_detail=False, now=None):
    from bdh_sdk import units

    from ..rules import _local_tz

    now = now or timezone.now()
    links, stay = _asked_before(install, now)
    if _before_snapshot is not None:
        _before_snapshot()
    with snapshot():
        current = rev()
        if _after_rev is not None:
            _after_rev()
        fresh = _fresh(install)
        who = principal(fresh, payload, generation)
        if with_detail and not who.detail:
            raise _err("not_admitted", "detail needs an admin's read ticket")
        shares = access.shared_list()
        safe = who.cls == GUEST_P or (who.cls is None and access.capped(fresh.app_id, shares))
        ctx = Ctx(fresh, who, shares, safe, generation, now, links=links, stay=stay)
        ctx.seen = seen = Seen(fresh, who, shares)
        every = list(Appliance.objects.all().order_by("key"))
        ctx.by_pk = {a.pk: a for a in every}
        targets = [a for a in every if (key is None or a.key == key) and seen(a)]
        if key is not None and not targets:
            raise _err("not_found", "no such appliance")
        if safe:
            targets = [a for a in targets if access.guest_target(a, shares)]
        apps = [appliance_view(ctx, a, with_detail) for a in targets]
        hub_incidents = []
        if not safe and key is None:
            for i in (Incident.objects.filter(appliance__isnull=True, state__in=LIVE_STATES)
                      .prefetch_related("children").order_by("-opened_at")):
                if incident_visible(i, seen, ctx.by_pk):
                    hub_incidents.append(incident(i, False))
        unit_system = "imperial" if units.units().imperial else "metric"
        tz = str(_local_tz())
    if safe:
        apps = [g for g in (guest_view(d) for d in apps) if g is not None]
        if key is not None and not apps:
            raise _err("not_found", "no such appliance")
    return {"rev": current, "units": unit_system, "tz": tz, "role": who.cls or "app", "appliances": apps,
            "hub_incidents": hub_incidents, "found": found() if who.cls == ADMIN_P else []}
