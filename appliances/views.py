"""The admin's Appliances page, and the Connectors section of hub settings."""
import logging
import re
import time
from datetime import datetime
from urllib.parse import urlencode

from django.db import IntegrityError, transaction
import requests
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from appliance_history.store import FenceUnavailable
from bdh_sdk import appliances as ap
from broker.models import AppInstall
from hub_settings.views import _render, staff_page

from . import connector, howto, identity, outbox, rules, worker
from .control import quiesce, results
from .models import FAILED, LIVE_STATES, OPEN, PENDING, Appliance, Delivery, Incident, Mapping

VERDICT_LABELS = {ap.GOOD: "Good", ap.CHECK: "Worth a look", ap.PROBLEM: "Problem", ap.CRITICAL: "Urgent",
                  ap.UNKNOWN: "Offline"}
# The icon (an <svg><symbol> id in the template) for each verdict and incident severity.
ICONS = {ap.GOOD: "good", ap.MAINTENANCE: "maint", ap.CHECK: "check", ap.PROBLEM: "warn", ap.CRITICAL: "error",
         ap.UNKNOWN: "unknown"}
HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,252})")


# -- the Appliances page --------------------------------------------------------------------------

def _age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min"
    if seconds < 36 * 3600:
        return f"{round(seconds / 3600)} h"
    return f"{round(seconds / 86400)} d"


def _qr(url):
    if not url:
        return ""
    try:
        from bdh_sdk.qr import qr_svg

        return qr_svg(url)
    except Exception:  # noqa: BLE001 - the QR is a nicety
        return ""


def _value_text(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.1f}".rstrip("0").rstrip(".")
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) or "none"
    return "—" if value is None else str(value)


def _clock12(dt):
    """"Dec 6, 2:05 PM": the card never shows a 24-hour time (UX)."""
    return f"{dt:%b} {dt.day}, {dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def _event(e):
    at = e.get("at")
    text = ""
    if isinstance(at, (int, float)):
        text = _clock12(datetime.fromtimestamp(at, tz=outbox.site_tz()))
    data = e.get("data") if isinstance(e.get("data"), dict) else {}
    return {"kind": str(e.get("kind", "")).replace("_", " "), "at_text": text,
            "data": ", ".join(f"{k} {_value_text(v)}" for k, v in data.items())}


def _card(appliance, now):
    from . import registry

    # The effective contract's units: an extension's sensors have theirs too.
    units = {s: d.unit for s, d in registry.sensors(appliance).items()}
    if not units:
        try:
            units = {s: d.unit for s, d in ap.get_type(appliance.type).sensors.items()}
        except ValueError:
            units = {}
    values = [{"sensor": v.sensor, "text": _value_text(v.value), "unit": units.get(v.sensor, "") if v.value is not None
               and not isinstance(v.value, (bool, list)) else "", "source": v.source,
               "age": _age((now - v.observed_at).total_seconds())} for v in appliance.values.all()]
    current = {v.sensor: v.value for v in appliance.values.all()}
    pct = current.get("hot_water_pct") if appliance.type.startswith("water_heater/") else None
    incidents = list(appliance.incidents.filter(state__in=LIVE_STATES).order_by("hidden", "-opened_at"))
    maintenance = [{"incident": i, "qr": _qr((i.howto or {}).get("url"))}
                   for i in incidents if i.severity == ap.MAINTENANCE and not i.hidden]
    alerts = [i for i in incidents if i.severity != ap.MAINTENANCE and not i.hidden]
    deliveries = list(Delivery.objects.filter(incident__appliance=appliance, status__in=[PENDING, FAILED])
                      .exclude(last_error="").order_by("-created")[:5])
    mapping = getattr(appliance, "mapping", None)
    # A critical alert keeps the "problem" verdict but shows as its own, louder level.
    level = appliance.verdict
    if level == ap.PROBLEM and any(i.severity == ap.CRITICAL for i in alerts):
        level = ap.CRITICAL
    for i in alerts:
        i.icon = ICONS.get(i.severity, "check")
    for i in incidents:
        i.opened_text = _clock12(timezone.localtime(i.opened_at, outbox.site_tz())) if i.opened_at else ""
    connected = getattr(appliance, "connected", True)
    removing = appliance.remove_requested_at is not None
    since = ""
    if not connected and not removing:
        from . import bindings

        ended = bindings.last(appliance)
        since = when(ended.until) if ended is not None and ended.until else ""
    return {
        "appliance": appliance,
        "no_connector": not connected and not removing,
        "removing": removing,
        "no_connector_since": since,
        "verdict": appliance.verdict,
        "level": level,
        "icon": ICONS.get(level, "unknown"),
        "verdict_label": ("Not set up" if level == ap.UNKNOWN and not (mapping and mapping.approved)
                          else VERDICT_LABELS.get(level, level)),
        "checked": results.clock(appliance.verdict_at) if appliance.verdict_at else "",
        "pct": round(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None,
        "maintenance": maintenance,
        "alerts": alerts,
        "incidents": incidents,
        "values": values,
        "events": [_event(e) for e in (appliance.recent_events or [])[:10] if isinstance(e, dict)],
        "deliveries": deliveries,
        "mapping": mapping,
        "source": (mapping.source if mapping else "") or "",
        "error": mapping.last_error if mapping else "",
        "identity": identity.header(appliance),
    } | _reported_card(appliance) | (_loose_card(appliance) if (not connected or removing) else {}) \
        | _control_card(appliance, now)


def _reported_card(appliance):
    """An appliance its connector found and an admin connected (M5): the readings are the connector's own
    ("Reported by PetKit", §5.5 layer 2, never shown as verified), the card is read-only, and "Open
    PetKit ›" goes to the app's own page when it has one. One an older hub image added during a rollback
    is fenced until an admin connects it on Settings → Connectors."""
    if not appliance.source_app:
        return {"reported_by": "", "open_url": "", "open_name": "", "not_approved": False}
    from broker import remote

    install = AppInstall.objects.filter(app_id=appliance.source_app).first()
    name = _install_name(install) if install is not None else appliance.source_app
    has_ui = install is not None and "ui" in remote.capabilities(install.manifest or {})
    return {"reported_by": name, "open_url": f"/apps/{appliance.source_app}/" if has_ui else "",
            "open_name": name, "not_approved": appliance.approved_at is None, "source": ""}


def _control_card(appliance, now):
    """The Controls section and the Changes list (plan §7), for an appliance whose contract has
    controls."""
    from .control import common, ui

    contract = common.contract_of(appliance)
    if common.transport_for(appliance) == common.EXECUTE:
        from .control import execute_path

        contract = execute_path.effective_contract(appliance)  # what it may be sent, not what it declares
    if contract is None or not contract.controls:
        return {"controls": None, "changes": [], "changes_more": False}
    rows, more = ui.changes(appliance, now=now)
    # An appliance its connector registered (M5) is read-only here: its app's page sends, through the
    # hub confirm sheet (H2). Its section says so (or that control is paused); its Changes list stays.
    controls = ui.section(appliance, now=now)
    return {"controls": controls, "changes": rows, "changes_more": more}


def _loose_card(appliance):
    """No connector reads it, or it is being removed: no verdict colours, alerts, "checked" or "via"
    (UX spec E, E2). Readings stay, with their ages."""
    from . import bindings

    removing = appliance.remove_requested_at is not None
    return {
        "level": "loose", "icon": "unplug", "maintenance": [], "alerts": [], "checked": "", "source": "",
        "error": "", "deliveries": [],
        "verdict_label": "Being removed" if removing else "No connector",
        "loose_head": ("Being removed. The hub keeps trying." if removing
                       else "Nothing is reading it. Readings and history are kept."),
        "connect_url": ("" if removing or not bindings.candidates(appliance)
                        else reverse("appliances_connect", args=[appliance.key])),
    }


@staff_page
def appliances_page(request):
    from . import bindings

    now = timezone.now()
    appliances = (Appliance.objects.annotate(connected=bindings.ACTIVE).select_related("mapping")
                  .prefetch_related("values"))
    cards = [_card(a, now) for a in appliances]
    loose = [c["appliance"].name for c in cards if c["no_connector"]]
    return render(request, "appliances/appliances.html", {
        "cards": cards,
        "no_connector_note": no_connector_note(loose),
        "hub_alerts": list(Incident.objects.filter(appliance__isnull=True, family=rules.HISTORY,
                                                   state__in=LIVE_STATES).order_by("-opened_at")),
        "acked": request.GET.get("acked") == "1",
        "paused": quiesce.notice(),
    })


def names_text(names, most=3):
    """"A", "A and B", "A, B and C", "A, B, C and 2 more"."""
    names = list(names)
    if len(names) > most:
        return f"{', '.join(names[:most])} and {len(names) - most} more"
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def no_connector_note(names):
    """The /appliances/ note for appliances no connector reads (UX spec E)."""
    if not names:
        return ""
    if len(names) == 1:
        return f"{names[0]} has no connector."
    return f"{len(names)} appliances have no connector: {names_text(names)}."


def when(dt, now=None):
    """``dt`` for people: "Today, 2:05 PM", "Yesterday, 6:15 PM", "Mon, Nov 30, 9:00 AM" (hub time)."""
    if dt is None:
        return ""
    tz = rules._local_tz()
    local = timezone.localtime(dt, tz)
    today = timezone.localtime(now or timezone.now(), tz).date()
    clock = f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"
    days = (today - local.date()).days
    if days == 0:
        return f"Today, {clock}"
    if days == 1:
        return f"Yesterday, {clock}"
    return f"{local:%a}, {local:%b} {local.day}, {clock}"


def _howto_url(pk):
    url = ((get_object_or_404(Incident, pk=pk).howto or {}).get("url") or "")
    if not url:
        raise Http404("no how-to link")
    return url


@staff_page
def howto_info(request, pk):
    try:
        return JsonResponse(howto.info(_howto_url(pk)))
    except howto.HowtoError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    except requests.RequestException:
        return JsonResponse({"error": "couldn't fetch the guide"}, status=502)


@staff_page
def howto_page(request, pk, page):
    try:
        data = howto.page_png(_howto_url(pk), page)
    except (howto.HowtoError, requests.RequestException):
        raise Http404("page unavailable")
    response = HttpResponse(data, content_type="image/png")
    response["Cache-Control"] = "private, max-age=86400"
    return response


@staff_page
@require_POST
def acknowledge(request, pk):
    incident = get_object_or_404(Incident, pk=pk)
    if incident.state == OPEN:
        outbox.acknowledge(incident)
    return redirect(reverse("appliances") + "?acked=1")


# -- Settings → Connectors ---------------------------------------------------------------------------

def _connector_installs():
    from broker.remote import is_connector

    return [i for i in AppInstall.objects.order_by("app_id") if is_connector(i.manifest)]


def _types(install):
    return [t for t in (install.manifest or {}).get("appliance_types") or () if isinstance(t, str)]


def _known_type(type_id):
    try:
        ap.get_type(type_id)
    except ValueError:
        return False
    return True


def _type_title(type_id):
    try:
        return ap.get_type(type_id).title
    except ValueError:
        return type_id


def _name_for(app_id):
    from broker.names import name_for

    return name_for(app_id)


def _install_name(install):
    from broker.names import install_name

    return install_name(install)


def _status(appliance):
    mapping = getattr(appliance, "mapping", None)
    if mapping is None or not mapping.approved:
        return "Not mapped yet"
    return f"Mapped (version {mapping.version})"


def _app_label(install=None, app_id=""):
    if install is not None:
        return _install_name(install)
    from broker.names import app_name

    return app_name(app_id)


def _was_read_by(binding, now=None):
    """"Was read by Rheem Water Heater until Today, 2:05 PM[, when an update changed its publisher]"."""
    if binding is None or binding.until is None:
        return ""
    from .models import Binding

    text = f"Was read by {_app_label(binding.install, binding.app_id)} until {when(binding.until, now)}"
    if binding.ended == Binding.PUBLISHER_CHANGED:
        text += ", when an update changed its publisher"
    return text


def _loose_rows(now):
    """The "No connector" card: appliances no connector reads, with being-removed ones last."""
    from . import bindings, remove

    rows = []
    for a in Appliance.objects.unbound().select_related("mapping").order_by("remove_requested_at", "name", "key"):
        removing = a.remove_requested_at is not None
        cands = [] if removing else bindings.candidates(a)
        failed = remove.last_failure(a) if removing else ""
        rows.append({
            "appliance": a, "type_title": _type_title(a.type), "removing": removing,
            "was": "" if removing else _was_read_by(bindings.last(a), now),
            "connect": bool(cands),
            "noun": _type_title(a.type).lower(),
            "removing_text": ("Still being removed: the history database didn't answer. The hub tries again by itself."
                              if failed == remove.HISTORY_FAILED
                              else "Still being removed. The hub tries again by itself."),
        })
    return rows


FLASH = "appliances_flash"
RETRY_REASONS = {"history": "the history database didn't answer", "other": "something on the hub failed"}


def _flash(request, **what):
    """A note for the next Connectors page, kept on the server (never text from the URL): names are
    looked up here, when the redirect is made."""
    request.session[FLASH] = {k: str(v)[:80] for k, v in what.items()}


def _notes(request):
    """The Connectors page's one-off notes. Text from the session (set by this hub) or built here from
    an appliance that is still being removed; the URL carries only a reason key and an appliance key."""
    q = request.GET
    flash = request.session.pop(FLASH, None) or {}
    out = {"removed": flash.get("removed", ""), "connected": flash.get("connected", ""), "gone": flash.get("gone", ""),
           "connected_to": flash.get("to", ""), "remove_failed": q.get("remove_failed") == "1",
           "remove_partial": "", "retry_failed": "", "retry_reason": "",
           "control_on": flash.get("control_on", ""), "control_off": flash.get("control_off", ""),
           "control_err": flash.get("control_err", ""), "control_why": flash.get("control_why", ""),
           "guests_on": flash.get("guests_on", ""), "guests_off": flash.get("guests_off", ""),
           "guests_err": flash.get("guests_err", ""), "guests_stale": flash.get("guests_stale", ""),
           "ignored_name": flash.get("ignored", ""), "ignored_pk": flash.get("ignored_pk", ""),
           "connect_err": flash.get("connect_err", "")}
    key, ident = q.get("key", ""), q.get("id", "")
    removing = (Appliance.objects.filter(key=key, pk=int(ident), remove_requested_at__isnull=False)
                .values_list("name", flat=True).first() if key and ident.isdigit() else None)
    if removing:
        if q.get("partial") == "1":
            out["remove_partial"] = removing
        reason = RETRY_REASONS.get(q.get("retry", ""))
        if reason:
            out["retry_failed"], out["retry_reason"] = removing, reason
    return out


def _control_row(appliance):
    """Settings → Connectors: allowing control of ``appliance`` (plan §7.7), or None when its contract
    has no controls."""
    from .control import common, gate, policy

    transport = common.transport_for(appliance)
    if transport == common.EXECUTE:
        # M5 H2 §2: a connector appliance's authority is its admitted contract plus this approval; no
        # ESPHome mapping, write gate or mapping roles. Connect comes first (fail closed, Q5).
        contract, _ = policy.effective_authority(appliance)
        if appliance.approved_at is None:
            return None
    elif transport == common.INHUB:
        contract = common.contract_of(appliance)
    else:
        return None
    if contract is None or not contract.controls:
        return None
    can = ", ".join((c.label or n).lower() for n, c in contract.controls.items())
    if transport == common.INHUB and not gate.is_open():
        return {"state": "gate_closed", "can": can}
    state = policy.approval_state(appliance.pk, transport=transport)
    return {"state": {"ok": "on", "renew": "renew"}.get(state, "allow"), "can": can,
            "warns": _CONTROL_WARNS.get(_base_type(appliance.type), ())}


#: The facts under "Allow control", per base type (a feeder or lights never get the water heater's).
_CONTROL_WARNS = {
    "water_heater/1": ("It heats water. Changes affect hot water for anyone staying.",
                       "Not yet tested on this heater."),
}


def _base_type(type_id):
    from .control import nouns

    return nouns.base_of(type_id)


def _guest_row(install, shares):
    """Settings → Connectors: "Guests can see its appliances" for ``install`` (M8 plan §2.5).

    ``state``: ``on`` (shared: its own entry names this install and its verified publisher), ``off``,
    ``lapsed`` (an entry for this install names another publisher: an update changed it, so it is off
    until shared again) or ``locked`` (the hub can't vouch for its publisher, so it can't be shared)."""
    from .bindings import trusted_publisher
    from .control import access

    publisher = trusted_publisher(install)  # what an enable from this page shares (r1 H2: posted back)
    if access.connector_shared(install, shares):
        return {"state": "on", "publisher": publisher}
    if not publisher:
        return {"state": "locked"}
    if any(pk == install.pk for pk, _pub in getattr(shares, "connectors", ())):
        return {"state": "lapsed", "publisher": publisher}
    return {"state": "off", "publisher": publisher}


@staff_page
def connectors(request, errors=None, form=None, status=200):
    from broker import grants

    from hub_settings.account import account_admin, account_keys

    from . import bindings, connector_ops
    from .control import access

    now = timezone.now()
    admin = account_admin(request)  # a wall screen never asks an app for account data (review A1)
    notes = _notes(request)
    shares = access.shared_list()
    rows = []
    for install in _connector_installs():
        types = _types(install)
        items = []
        for a in bindings.bound_to(install).select_related("mapping"):
            own = bool(a.local_id)  # its connector found it (M5): no mapping; connected or fenced
            items.append({"appliance": a, "type_title": _type_title(a.type), "own": own,
                          "status": ("Connected" if a.approved_at else "") if own else _status(a),
                          "approved": (a.approved_at is not None) if own
                          else bool(getattr(a, "mapping", None) and a.mapping.approved),
                          "change": bool(bindings.candidates(a)),
                          # M5 H2: Connect is the grant; Allow control is the admin's control approval.
                          "control": _control_row(a),
                          "unapproved": a.approved_at is None,
                          # Under its reading app's own header: no "Reading from" line (the same app).
                          "source": _source_line(install, install.app_id) if own else ""})
        # An app that finds its appliances itself (appliances.register) adds none by hand here.
        finds = grants.APPLIANCES_REGISTER in (install.requested_permissions or ())
        account = _account_line(request, install) if admin and account_keys(install) else None
        rows.append({"install": install, "name": _install_name(install), "types": [(t, _type_title(t)) for t in types],
                     "appliances": items, "guests": _guest_row(install, shares), "finds": finds,
                     "settle_note": _settle_note(install), "account": account,
                     "account_app": bool(account_keys(install))})
    form = form or {}
    q = request.GET
    # An account connector's machines are picked on its own Settings page (Listen), never here (#592).
    on_page = {r["install"].app_id for r in rows if r["account_app"]}
    found = _found_rows([p for p in connector_ops.found() if p.app_id not in on_page],
                        just_ignored=notes.pop("ignored_pk", ""))
    response = _render(request, "appliances/connectors.html", "connectors", paused=quiesce.notice(), rows=rows,
                       loose=_loose_rows(now),
                       found=found, ignored=_ignored_rows(connector_ops.ignored()),
                       errors_for=(errors or {}).get(form.get("app_id"), {}), form=form,
                       created=q.get("created", ""), deleted=q.get("deleted") == "1", status=status, **notes)
    if any(r["account_app"] for r in rows):
        response["Cache-Control"] = "private, no-store"  # it can carry an account's state (review A1)
    return response


def _account_line(request, install):
    """The sign-in line on an account connector's card, linking to its Settings page (ux.md §5)."""
    from hub_settings import account

    state, rev = account.read_state(request, install)
    return {**account.connectors_line(install, state, rev, _install_name(install)),
            "url": reverse("hub_settings_app", args=[install.app_id])}


def _settle_note(install):
    """§13.6: the muted note under a connector whose last build changed how results settle, or None."""
    from .control import settle_notes

    note = settle_notes.live(install.pk)
    if note is None:
        return None
    return {"pk": note.pk, "text": settle_notes.note_text(note.version, note.changes)}


@staff_page
@require_POST
def settle_note_dismiss(request, pk):
    """Settings → Connectors: the ✕ on a connector's settle note. Idempotent; the next build clears it."""
    from .models import SettleNote

    SettleNote.objects.filter(pk=pk, dismissed_at__isnull=True).update(dismissed_at=timezone.now())
    return redirect(reverse("appliances_connectors"))


# -- proposals (M5: a connector's appliances.register; an admin connects or ignores each) ----------------

CONNECT_ERRORS = {
    "gone": "It's no longer waiting. Nothing has changed.",
    "bad_name": "Give it a name of at most 80 characters.",
    "not_a_connector": "Its app can't read it now. Nothing has changed.",
    "key_taken": "The hub couldn't give it an id. Try again.",
    "type_changed": "Its app now says it's another kind of appliance. Nothing has changed.",
    "other_connector": "Another app reads it now. Nothing has changed.",
    "changed": "It changed since you opened this page. Nothing has changed. Check it and try again.",
    "busy": "Its app is updating. Nothing has changed. Try again in a minute.",
}


def _source_line(install, section_app_id):
    """"Reading from: <app>" for an appliance read by ``install``, shown under a section or header of
    ``section_app_id``; "" when that is the same app (the header already says it)."""
    if install is None or install.app_id == section_app_id:
        return ""
    return f"Reading from: {_install_name(install)}"


def _app_names():
    from broker.models import AppInstall

    return {i.app_id: _install_name(i) for i in AppInstall.objects.all()}


def _installs():
    from broker.models import AppInstall

    return {i.app_id: i for i in AppInstall.objects.all()}


def _stamp(p, installs):
    from . import connector_ops

    i = installs.get(p.app_id)
    return connector_ops.connect_stamp(p, i if i is not None and i.pk == p.install_id else None)


def _found_rows(proposals, just_ignored=""):
    """Found by apps. ``just_ignored``: the pk of the proposal the admin ignored on the last page; its
    card stays in place as an "Ignored" note with a Connect button (UX: no toast)."""
    from .models import ApplianceProposal, IgnoredProposal

    installs = _installs()
    names = {a: _install_name(i) for a, i in installs.items()}
    from .control import nouns

    from broker.names import name_for

    def app(p):  # never the bare id: the one place that names apps (broker.names)
        return names.get(p.app_id) or name_for(p.app_id)

    def line(p):
        return nouns.found_line(app(p), p.type, [p.name])

    rows = [{"p": p, "app": app(p), "line": line(p),
             "stamp": _stamp(p, installs), "ignored": False} for p in proposals]
    if just_ignored.isdigit():
        p = ApplianceProposal.objects.filter(pk=int(just_ignored)).first()
        if p is not None and IgnoredProposal.objects.filter(app_id=p.app_id, local_id=p.local_id).exists():
            rows.append({"p": p, "app": app(p), "line": line(p),
                         "stamp": _stamp(p, installs), "ignored": True})
            rows.sort(key=lambda r: (r["p"].app_id, r["p"].name, r["p"].local_id))  # the Meta order
    return rows


def _ignored_rows(pairs):
    installs = _installs()
    names = {a: _install_name(i) for a, i in installs.items()}
    return [{"row": r, "p": p, "app": names.get(r.app_id) or _name_for(r.app_id),
             "stamp": _stamp(p, installs) if p is not None else "",
             "type_title": _type_title(p.type) if p is not None else ""} for r, p in pairs]


def _posted_proposal(request, pk):
    from .models import ApplianceProposal

    return ApplianceProposal.objects.filter(pk=pk).first()


def _account_check(request, p):
    """For an account connector's proposal (review A3): the account's current list, read outside every lock,
    or ``ConnectError("changed")`` when it can't vouch for the machine now. None for any other connector."""
    from broker.models import AppInstall
    from hub_settings import account

    from . import connector_ops

    install = AppInstall.objects.filter(pk=p.install_id, app_id=p.app_id).first()
    if install is None or not account.account_keys(install):
        return None
    check = account.listen_check(request, install, p.local_id) if account.account_admin(request) else None
    if check is None:
        raise connector_ops.ConnectError("changed")
    return check


@staff_page
@require_POST
def proposal_connect(request, pk):
    from broker import leases

    from . import connector_ops

    p = _posted_proposal(request, pk)
    if p is None:
        _flash(request, connect_err=CONNECT_ERRORS["gone"])
        return redirect(reverse("appliances_connectors"))
    name = request.POST.get("appliance_name")
    try:
        check = _account_check(request, p)
        appliance = connector_ops.connect(p.pk, request.user, name=name if name is not None else None,
                                          stamp=request.POST.get("stamp", ""), account_check=check)
    except connector_ops.ConnectError as exc:
        _flash(request, connect_err=CONNECT_ERRORS.get(exc.code, CONNECT_ERRORS["gone"]))
        return redirect(reverse("appliances_connectors") + "#found")
    except leases.Busy:
        _flash(request, connect_err=CONNECT_ERRORS["busy"])
        return redirect(reverse("appliances_connectors") + "#found")
    _flash(request, connected=appliance.name, to=_app_names().get(p.app_id, p.app_id))
    return redirect(reverse("appliances_connectors") + f"#appliance-{appliance.key}")


@staff_page
@require_POST
def proposal_ignore(request, pk):
    from . import connector_ops

    p = connector_ops.ignore(pk)
    if p is not None:
        _flash(request, ignored=p.name, ignored_pk=p.pk)
    return redirect(reverse("appliances_connectors") + (f"#found-{p.pk}" if p is not None else ""))


@staff_page
@require_POST
def ignored_forget(request, pk):
    """"Stop ignoring" an ignored device its app doesn't propose now (after a reinstall): it comes back
    under Found the next time the app reports it."""
    from . import connector_ops

    connector_ops.unignore(pk)
    return redirect(reverse("appliances_connectors"))


@staff_page
@require_POST
def appliance_approve(request, key):
    """Connect again an appliance that is bound but not connected (an older hub image added it)."""
    from . import connector_ops

    appliance = _posted_appliance(request, key)
    if appliance is not None and connector_ops.approve_existing(appliance.pk, request.user):
        _flash(request, connected=appliance.name, to=_status_app(appliance))
    return redirect(reverse("appliances_connectors") + f"#appliance-{key}")


def _status_app(appliance):
    from . import bindings

    b = bindings.active(appliance)
    return _install_name(b.install) if b is not None else ""


def _key_from(name):
    key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64].strip("-")
    return key


@staff_page
@require_POST
def appliance_new(request, app_id):
    from . import bindings

    install = AppInstall.objects.filter(app_id=app_id).first()
    if install is None:  # uninstalled since the page was shown: a note, not a 404
        from broker import names

        # Only a name the hub knows (its catalog), never text from the URL.
        _flash(request, gone=names._clean(names._catalog_app(app_id, None).get("name")) or "That connector")
        return redirect(reverse("appliances_connectors"))
    from broker.remote import is_connector

    if not is_connector(install.manifest):
        raise Http404("not a connector")
    name = request.POST.get("label", "").strip()
    key = request.POST.get("key", "").strip().lower() or _key_from(name)
    type_id = request.POST.get("type", "")
    errors = {}
    if not name:
        errors["name"] = "Give it a name."
    elif len(name) > 80:
        errors["name"] = "At most 80 characters."
    if not ap._KEY_RE.fullmatch(key or ""):
        errors["key"] = "Lowercase letters, digits, - and _, starting with a letter or digit."
    else:
        try:
            bindings.check_key(key)
        except bindings.KeyTaken as exc:
            errors["key"] = str(exc)
    if type_id not in _types(install):
        if type_id and _known_type(type_id):
            # A type it read when the page was shown: an update dropped it, and with it maybe the
            # picker, so the note goes above the form.
            errors["form"] = (f"{_install_name(install)} can't read a {_type_title(type_id).lower()} now. "
                              "Nothing has changed.")
        else:
            errors["type"] = "Pick a type this connector reads."
    status = 400
    if not errors:
        from broker import leases

        try:
            bindings.create_appliance(key, install, type_id, name, by=request.user)
        except bindings.KeyTaken as exc:  # added meanwhile
            errors["key"] = str(exc)
        except IntegrityError:
            errors["key"] = bindings.KeyTaken("Another appliance has this id.").args[0]
        except leases.Busy:
            # An update, an uninstall or another change of it is running: nothing was added.
            errors["form"] = f"{_install_name(install)} is updating. Nothing has changed. Try again in a minute."
            status = 409
        except bindings.BindError as exc:
            if str(exc) == "gone_install" or not AppInstall.objects.filter(pk=install.pk).exists():
                _flash(request, gone=_install_name(install))
                return redirect(reverse("appliances_connectors"))
            # Above the form: an update that dropped the type also hides the form's type picker.
            errors["form"] = (f"{_install_name(install)} can't read a {_type_title(type_id).lower()} now. "
                              "Nothing has changed.")
            status = 409
    if errors:
        return connectors(request, errors={app_id: errors},
                          form={"app_id": app_id, "name": name, "key": key, "type": type_id}, status=status)
    return redirect(reverse("appliances_mapping", args=[key]))


def _posted_appliance(request, key):
    """The appliance a Remove or Retry form was rendered for: its pk (a hidden field) AND its key, so a
    stale page never acts on another appliance that reuses the key. None when that one is gone."""
    try:
        pk = int(request.POST.get("pk", ""))
    except ValueError:
        return None
    return Appliance.objects.filter(pk=pk, key=key).first()


@staff_page
@require_POST
def appliance_delete(request, key):
    from . import remove

    appliance = _posted_appliance(request, key)
    if appliance is None:  # gone already (removed meanwhile), or the key is another appliance's now
        return redirect(reverse("appliances_connectors"))
    name = appliance.name
    try:
        remove.remove(appliance)
    except Exception:  # noqa: BLE001 - usually the history database being unreachable
        logging.getLogger(__name__).warning("couldn't remove appliance %s", key, exc_info=True)
        marked = Appliance.objects.filter(pk=appliance.pk, remove_requested_at__isnull=False).exists()
        if not marked:
            return redirect(reverse("appliances_connectors") + "?remove_failed=1")
        if remove.last_failure(appliance) == remove.HISTORY_FAILED:
            return redirect(reverse("appliances_connectors"))  # its row says it's still being removed
        return redirect(reverse("appliances_connectors") + "?" + urlencode({"partial": "1", "key": key,
                                                                             "id": appliance.pk}))
    # The banner names what went ("Water heater removed.").
    _flash(request, removed=name)
    return redirect(reverse("appliances_connectors") + "?done=removed")


@staff_page
@require_POST
def appliance_retry_remove(request, key):
    """"Retry now" on an appliance still being removed: a removal an uninstall prepared is decided first
    (``remove.resolve_prepared``), then a confirmed one is finished."""
    from . import remove

    appliance = _posted_appliance(request, key)
    if appliance is None or appliance.remove_requested_at is None:
        return redirect(reverse("appliances_connectors"))
    if appliance.remove_confirmed_at is None:
        remove.resolve_prepared(pks=[appliance.pk])
        appliance = Appliance.objects.filter(pk=appliance.pk).first()
        if appliance is None or appliance.remove_requested_at is None:
            return redirect(reverse("appliances_connectors"))
        if appliance.remove_confirmed_at is None:
            return redirect(reverse("appliances_connectors") + "?" + urlencode(
                {"retry": "other", "key": appliance.key, "id": appliance.pk}))
    try:
        remove.finish(appliance.pk, appliance.key)
    except remove.NotRemoved as exc:
        step = exc.step if exc.step in RETRY_REASONS else "other"
        return redirect(reverse("appliances_connectors") + "?" + urlencode(
            {"retry": step, "key": appliance.key, "id": appliance.pk}))
    _flash(request, removed=appliance.name)
    return redirect(reverse("appliances_connectors") + "?done=removed")


# -- connecting an appliance to a connector (the review page) ----------------------------------------------

def _sources_text(mapping):
    from . import bindings

    s = bindings.sources_of(mapping)
    if s["primary"] == "esphome":
        host = (mapping.esphome_host or "").strip()
        return f"ESPHome board {host}, then Home Assistant" if s.get("fallback") else f"ESPHome board {host}"
    if s["primary"] == "ha":
        return "Home Assistant"
    return "Not mapped yet"


def _mapped_text(mapping):
    from . import bindings

    if mapping is None or not mapping.approved:
        return "Not mapped yet"
    ids = [r for r in (mapping.roles or {})]
    return ", ".join(bindings.role_labels(mapping.spec or {}, ids)) or "Not mapped yet"


def _publisher_cell(now_pub, after_pub):
    if not after_pub:
        return {"text": "", "flag": "Unknown"}
    if now_pub and now_pub != after_pub:
        return {"text": after_pub, "flag": "Different"}
    return {"text": after_pub, "flag": ""}


def _compare(appliance, target, spec_dict, now):
    from . import bindings

    current = bindings.active(appliance)
    mapping = getattr(appliance, "mapping", None)
    review = bindings.review_mapping(mapping, spec_dict)
    target_name = _install_name(target)
    if current is not None:
        now_connector = _install_name(current.install)
        now_pub = current.publisher or bindings.trusted_publisher(current.install)
    else:
        ended = bindings.last(appliance)
        now_connector = "No connector"
        if ended is not None and ended.until:
            now_connector += f" ({_app_label(ended.install, ended.app_id)} until {when(ended.until, now)})"
        now_pub = ended.publisher if ended is not None else ""
    after_mapping = []
    if review["kept"]:
        after_mapping.append({"text": "Kept as is", "flag": ""})
    else:
        if review["unmapped"]:
            after_mapping.append({"text": f"Needs review: {names_text(review['unmapped'], most=99)} isn't mapped"
                                  if len(review["unmapped"]) == 1 else
                                  f"Needs review: {names_text(review['unmapped'], most=99)} aren't mapped",
                                  "flag": "warn"})
        if review["unused"]:
            after_mapping.append({"text": f"{target_name} doesn't use: {', '.join(review['unused'])}", "flag": ""})
        if not review["unmapped"] and not review["unused"]:
            after_mapping.append({"text": "Needs review", "flag": "warn"})
    return {
        "rows": [
            {"label": "Connector", "now": now_connector, "after": [{"text": target_name, "flag": ""}]},
            {"label": "Publisher", "now": now_pub or "Unknown",
             "after": [_publisher_cell(now_pub, bindings.trusted_publisher(target))]},
            # The sources come from the mapping: when its approval is cleared, nothing is read until it
            # is reviewed, so "Same" would be wrong.
            {"label": "Reads from", "now": _sources_text(mapping),
             "after": [{"text": "Same", "flag": ""} if review["kept"] else {"text": "Mapping needs review", "flag": "warn"}]},
            {"label": "Mapping", "now": _mapped_text(mapping), "after": after_mapping},
            {"label": "History", "now": "Kept", "after": [{"text": "Continues. Nothing is lost.", "flag": ""}]},
        ],
        "kept": review["kept"],
        "current": current,
    }


def _still_text(appliance, current):
    if current is not None:
        return f"{appliance.name} is still read by {_install_name(current.install)}."
    return f"{appliance.name} still has no connector."


@staff_page
def connect_page(request, key):
    """Connect an appliance to an installed connector, after the comparison (UX spec C, G)."""
    from broker import leases

    from . import bindings

    now = timezone.now()
    appliance = Appliance.objects.select_related("mapping").filter(key=key).first()
    if appliance is None:
        return redirect(reverse("appliances_connectors"))
    back = reverse("appliances_connectors")
    if appliance.remove_requested_at is not None or appliance.local_id:
        # A connector found it: it isn't moved to another connector (bindings.bind refuses "registered").
        return redirect(back)
    cands = bindings.candidates(appliance)
    wanted = (request.POST.get("to") if request.method == "POST" else request.GET.get("to")) or ""
    target = next((c for c in cands if c.app_id == wanted), None)
    if target is None and len(cands) == 1 and not wanted:
        target = cands[0]
    current = bindings.active(appliance)
    ctx = {"appliance": appliance, "candidates": [{"app_id": c.app_id, "name": _install_name(c)} for c in cands],
           "target": target, "target_name": _install_name(target) if target else "", "error": "", "stale": "",
           "compare": None, "token": "", "back": back}
    status = 200
    if target is None:
        if wanted:
            # Named from the hub's own records only (the install, else the catalog), never from the URL.
            from broker import names

            gone = AppInstall.objects.filter(app_id=wanted).first()
            label = (_install_name(gone) if gone is not None
                     else names._clean(names._catalog_app(wanted, None).get("name")) or "That connector")
            ctx["error"] = (f"{label} isn't installed any more. Nothing has changed."
                            + _nothing_suffix(appliance, current))
            status = 409
        elif not cands:
            return redirect(back)
        return _render(request, "appliances/connect.html", "connectors", status=status, **ctx)
    def fetch_failed():
        ctx["error"] = (f"{ctx['target_name']} didn't answer, so the hub can't compare the mapping. Nothing has "
                        f"changed: {_still_text(appliance, current)} Try again in a minute.")
        ctx["retry"] = True
        return _render(request, "appliances/connect.html", "connectors", status=502, **ctx)

    if request.method == "POST":
        # bind() asks the connector for its spec itself, inside its lease and pinned to the admitted
        # image; the token says whether that is what this page showed.
        try:
            _b, review = bindings.bind(appliance.key, target.app_id, by=request.user,
                                       token=request.POST.get("token", ""))
        except leases.Busy:
            ctx["error"] = f"{ctx['target_name']} is updating. Nothing has changed. Try again in a minute."
            status = 409
        except FenceUnavailable:
            ctx["error"] = "Couldn't connect right now. Nothing has changed. Try again in a moment."
            status = 503
        except connector.ConnectorError:
            return fetch_failed()
        except bindings.BindError as exc:
            code = str(exc)
            if code == "gone_appliance":
                _flash(request, removed=appliance.name)
                return redirect(back + "?done=removed")
            if code in ("gone_install", "not_a_connector"):
                ctx["error"] = (f"{ctx['target_name']} isn't installed any more. Nothing has changed."
                                + _nothing_suffix(appliance, current))
            elif code in ("removing", "registered"):
                return redirect(back)
            else:
                appliance = Appliance.objects.select_related("mapping").get(pk=appliance.pk)
                current = bindings.active(appliance)
                ctx["appliance"] = appliance
                ctx["stale"] = (f"Not connected: something changed since you opened this page. "
                                f"{_still_text(appliance, current)}")
            status = 409
        else:
            if review["kept"]:
                _flash(request, connected=appliance.name, to=ctx["target_name"])
                return redirect(back + "?done=connected")
            return redirect(reverse("appliances_mapping", args=[appliance.key]) + "?connected=1")
    try:
        target = AppInstall.objects.get(pk=target.pk)
        spec_dict, _image = bindings.pinned_spec(target)
    except (connector.ConnectorError, AppInstall.DoesNotExist):
        return fetch_failed()
    appliance = Appliance.objects.select_related("mapping").get(pk=appliance.pk)
    ctx["appliance"] = appliance
    ctx["compare"] = _compare(appliance, target, spec_dict, now)
    ctx["token"] = bindings.preview_token(appliance, target, spec_dict)
    return _render(request, "appliances/connect.html", "connectors", status=status, **ctx)


def _nothing_suffix(appliance, current):
    if current is None:
        return ""
    return f" {appliance.name} is still read by {_install_name(current.install)}."


# -- the mapping page ---------------------------------------------------------------------------------

def _ha_slug(text):
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", (text or "").lower())).strip("_")


def shared_prefix(entities):
    """The ``_``-bounded prefix every entity's object id starts with (HA's node-name prefix), or ''."""
    ids = [e.partition(".")[2] for e in entities]
    if len(ids) < 2:
        return ""
    words = ids[0].split("_")
    for n in range(len(words) - 1, 0, -1):
        prefix = "_".join(words[:n])
        if all(i == prefix or i.startswith(prefix + "_") for i in ids):
            return prefix
    return ""


def esphome_object_id(entity_id, device, entities=(), role_id=""):
    """The ESPHome object id behind an HA entity: its object id without the device-name prefix.

    HA prefixes entity ids with the ESPHome node name, which isn't always the device's (renamed)
    name, so the prefix all of the device's entities share counts too. A nameless entity is just
    the prefix; the role id is the best guess for it.
    """
    object_id = entity_id.partition(".")[2]
    prefixes = [_ha_slug(device.get("name")), _ha_slug(device.get("name_by_user")), shared_prefix(entities)]
    for prefix in prefixes:
        if prefix and object_id.startswith(prefix + "_") and len(object_id) > len(prefix) + 1:
            return object_id[len(prefix) + 1:]
    if role_id and object_id in prefixes:
        return role_id
    return object_id


def match_roles(spec, entities):
    """``{role: entity_id}`` for each role with a matching entity (the shortest, i.e. most exact, id)."""
    bound = {}
    for role_id, role in spec.roles.items():
        hits = sorted((e for e in entities if role.matches(e)), key=len)
        if hits:
            bound[role_id] = hits[0]
    return bound


def candidate_devices(spec, registry):
    """HA devices with entities matching the spec's roles, best first: ``[(device, entity_ids, matches)]``."""
    by_device = {}
    for e in registry.get("entities") or ():
        if e.get("device_id") and not e.get("disabled_by"):
            by_device.setdefault(e["device_id"], []).append(e["entity_id"])
    out = []
    for device in registry.get("devices") or ():
        entities = sorted(by_device.get(device.get("id"), ()))
        n = len(match_roles(spec, entities))
        if n:
            out.append((device, entities, n))
    out.sort(key=lambda t: (-t[2], (t[0].get("name_by_user") or t[0].get("name") or "").lower()))
    return out


def _device_label(device):
    name = device.get("name_by_user") or device.get("name") or device.get("id")
    model = " ".join(x for x in (device.get("manufacturer"), device.get("model")) if x)
    return f"{name} ({model})" if model else name


def _registry(instance):
    from bdh_sdk import ha

    try:
        return ha.get_registry(instance=instance), ""
    except Exception as exc:  # noqa: BLE001 - HAError or a dead connection; shown on the page
        return {}, f"Couldn't read Home Assistant's devices: {type(exc).__name__}"


@staff_page
def details_page(request, key):
    """What the appliance is: reported, known by its connector, or entered here. Admin only."""
    from . import bindings

    appliance = get_object_or_404(Appliance.objects.select_related("mapping"), key=key)
    if request.method == "POST":
        reset = [request.POST["reset_field"]] if request.POST.get("reset_field") in identity.NAMES else []
        posted = {} if reset else {n: request.POST[n] for n in identity.NAMES if n in request.POST}
        staff = identity.edit(appliance, posted, reset)
        if staff != (appliance.identity_staff or {}):
            Appliance.objects.filter(pk=appliance.pk).update(identity_staff=staff)
        return redirect(reverse("appliances_details", args=[appliance.key]) + "?saved=1")
    current = bindings.connector_of(appliance)
    return _render(request, "appliances/details.html", "connectors", appliance=appliance,
                   fields=identity.fields(appliance), type_title=_type_title(appliance.type),
                   read_by=_install_name(current) if current is not None else "No connector",
                   connector_history=connector_history(appliance),
                   saved=request.GET.get("saved") == "1")


BEGAN = {"added": "connected when it was added", "reinstall": "reconnected after a reinstall",
         "backfill": "connected when the hub was updated"}
ENDED = {"uninstall": "ended when uninstalled", "publisher_changed": "ended when an update changed its publisher",
         "removed": "ended when it was removed"}


def _day(dt, now):
    tz = rules._local_tz()
    local, today = timezone.localtime(dt, tz).date(), timezone.localtime(now, tz).date()
    if local == today:
        return "Today"
    if (today - local).days == 1:
        return "Yesterday"
    return f"{local:%b} {local.day}"


def connector_history(appliance, now=None):
    """The details page's "Connector history", newest first (UX spec F)."""
    from . import bindings
    from .models import Binding

    now = now or timezone.now()
    rows = bindings.history(appliance)
    out = []
    for i, b in enumerate(rows):
        name = _app_label(b.install, b.app_id)
        span = f"{_day(b.since, now)} – {'now' if b.until is None else _day(b.until, now)}"
        if b.approval == Binding.ADMIN:
            who = b.approved_by.get_username() if b.approved_by else ""
            began = f"connected by {who}" if who else "connected by an admin"
        else:
            began = BEGAN.get(b.approval, "connected")
        parts = [name, span, began]
        if b.until is not None:
            if b.ended == Binding.REBIND:
                newer = rows[i - 1] if i > 0 else None
                parts.append(f"ended when {_app_label(newer.install, newer.app_id)} took over" if newer
                             else "ended when another connector took over")
            elif b.ended in ENDED:
                parts.append(ENDED[b.ended])
        out.append(" · ".join(parts))
    return out


def _mapping_stamp(appliance, spec=None, pin=None):
    """``bindings.mapping_stamp``: the connector (binding, install attempt, image: the ``pin`` the spec
    came with), the spec the page was built from and the approved mapping version."""
    from . import bindings

    return bindings.mapping_stamp(appliance, spec.to_dict() if hasattr(spec, "to_dict") else spec, pin=pin)


@staff_page
@sensitive_post_parameters("esphome_key")
def mapping_page(request, key):
    from hub_settings import ha as ha_settings
    from hub_settings import vault

    from . import bindings

    appliance = get_object_or_404(Appliance, key=key)
    mapping = getattr(appliance, "mapping", None) or Mapping(appliance=appliance)
    data = request.POST if request.method == "POST" else request.GET
    errors = {}
    current = bindings.connector_of(appliance)
    removing = appliance.remove_requested_at is not None
    spec, spec_error, pin, served = None, "", None, []
    if current is not None and not removing:
        try:
            # The spec and exactly the connection it came from (binding, attempt, image): the stamp is
            # built from that pin, never from a later read. ``served``: who answered (checked at the save).
            spec, pin = bindings.pinned_mapping_spec(appliance, served=served)
        except connector.ConnectorError as exc:
            spec_error = str(exc)
    stamp = _mapping_stamp(appliance, spec, pin) if pin is not None else _mapping_stamp(appliance, None)
    stale = request.method == "POST" and request.POST.get("stamp", "") != stamp
    cands = bindings.candidates(appliance) if current is None and not removing else []

    instances = ha_settings.instances()
    instance = data.get("ha_instance") or mapping.ha_instance or ha_settings.default_id() or ""
    if instances and not any(i["id"] == instance for i in instances):
        instance = ha_settings.default_id()
    registry, registry_error = (_registry(instance) if instance and spec is not None else ({}, ""))
    devices = candidate_devices(spec, registry) if spec is not None else []
    device_id = data.get("ha_device") or mapping.ha_device or (devices[0][0]["id"] if devices else "")
    device_row = next((d for d in devices if d[0].get("id") == device_id), None)
    device, entities = (device_row[0], device_row[1]) if device_row else ({}, [])

    roles = []
    if spec is not None:
        auto = match_roles(spec, entities)
        same_device = device_id == mapping.ha_device
        for role_id, role in spec.roles.items():
            saved = (mapping.roles or {}).get(role_id, {}) if same_device else {}
            entity = data.get(f"role_{role_id}") if request.method == "POST" else None
            if entity is None:
                entity = saved.get("ha_entity") or auto.get(role_id, "")
            if entity and entity not in entities:
                entity = auto.get(role_id, "")
            object_id = (data.get(f"oid_{role_id}") or "").strip() if request.method == "POST" else ""
            if not object_id:
                object_id = (saved.get("esphome_object_id") if saved.get("ha_entity") == entity else "") or (
                    esphome_object_id(entity, device, entities, role_id) if entity else "")
            roles.append({"id": role_id, "role": role, "entity": entity, "object_id": object_id,
                          "options": [e for e in entities if e.split(".", 1)[0] == role.domain],
                          "auto": auto.get(role_id) == entity and bool(entity)})

    host = (data.get("esphome_host", mapping.esphome_host) or "").strip()
    try:
        port = int(data.get("esphome_port") or mapping.esphome_port or 6053)
    except ValueError:
        port, errors["esphome_port"] = mapping.esphome_port or 6053, "A port number, like 6053."
    secret = worker.secret_name(appliance.key)
    key_set = secret in vault.names(worker.VAULT_OWNER)

    save_busy = False
    if request.method == "POST" and (stale or current is None or removing):
        pass  # refused before anything changed: the page says why and keeps what was typed
    elif request.method == "POST":
        if spec is None:
            errors["spec"] = "The connector didn't answer, so the mapping can't be approved."
        if not device_row:
            errors["ha_device"] = "Pick the device."
        missing = [r["id"] for r in roles if r["role"].required and not r["entity"]]
        if missing:
            errors["roles"] = "Every required role needs an entity: " + ", ".join(missing) + "."
        bad_oid = [r["id"] for r in roles if r["entity"] and not ap._MATCH_RE.fullmatch(r["object_id"] or "")]
        if bad_oid:
            errors["roles"] = (errors.get("roles", "") + " ESPHome ids look wrong for: " + ", ".join(bad_oid)
                               + ".").strip()
        if host and not HOST_RE.fullmatch(host):
            errors["esphome_host"] = "A host name or IP address, like 192.168.10.28."
        if not 0 < port < 65536:
            errors["esphome_port"] = "A port number, like 6053."
        new_key = data.get("esphome_key", "")
        if new_key and not vault.available():
            errors["esphome_key"] = "The secret store has no key on this hub, so a key can't be saved."
        if not errors:
            try:
                key_set = _save_mapping(request, appliance, stamp, data, secret, key_set, host, port, instance,
                                        device_id, roles, spec, pin, served)
            except bindings.Stale:
                stale = True
            except FenceUnavailable:
                save_busy = True  # nothing changed: the page says to try again
            else:
                transaction.on_commit(worker.nudge)
                return redirect(reverse("appliances_mapping", args=[appliance.key]) + "?approved=1")

    if current is None and not removing:
        connect_url = (reverse("appliances_connect", args=[appliance.key]) if cands
                       else reverse("appliances_connectors") + f"#appliance-{appliance.key}")
    else:
        connect_url = ""
    return _render(request, "appliances/mapping.html", "connectors",
                   appliance=appliance, mapping=mapping, spec=spec, spec_error=spec_error,
                   instances=instances, instance=instance, registry_error=registry_error,
                   devices=[{"id": d.get("id"), "label": _device_label(d), "matches": n} for d, _e, n in devices],
                   device_id=device_id, roles=roles, host=host, port=port, key_set=key_set,
                   vault_ok=vault.available(), errors=errors, approved=request.GET.get("approved") == "1",
                   type_title=_type_title(appliance.type),
                   status=409 if stale else (400 if errors else (503 if save_busy else 200)),
                   save_busy=SAVE_BUSY if save_busy else "",
                   now=time.time(), read_by=_install_name(current) if current is not None else "",
                   no_connector=current is None, removing=removing, connect_url=connect_url, stale=stale,
                   stamp=stamp,
                   connected=(_install_name(current) if request.GET.get("connected") == "1" and current is not None
                              else ""))


SAVE_BUSY = "Couldn't save right now. Try again in a moment."


def _save_mapping(request, appliance, stamp, data, secret, key_set, host, port, instance, device_id, roles, spec,
                  pin, served=None):
    """Approve the mapping, only while the connector (and its image), the spec and the mapping version
    the form was opened against are still the ones in place (checked under the install, appliance and
    binding locks, in that order). The connection's recorded spec and sources follow the approved
    mapping. Returns whether a key is set.

    Under the key's exclusive history fence (taken before the hub transaction, left after it commits):
    a heartbeat or report accepted under the old mapping version either committed before the save or
    sees the new version and writes nothing (``appliance_history.store.exclusive``). Strict: when history
    is configured and the fence can't be taken, nothing is saved (``FenceUnavailable``: the page says to
    try again). Who answered the spec (``served``) must be the identity approved for the connector, under
    its install row lock (``bindings.identity_ok``)."""
    from hub_settings import vault

    from . import bindings

    with bindings.history_fence([appliance.key], strict=True), rules._lock, transaction.atomic():
        install_id = (bindings.Binding.objects.filter(appliance_id=appliance.pk, until__isnull=True)
                      .values_list("install_id", flat=True).first())
        locked_install = None
        if install_id is not None:
            locked_install = AppInstall.objects.select_for_update().filter(pk=install_id).first()
        locked = Appliance.objects.select_for_update().get(pk=appliance.pk)
        binding = bindings.Binding.objects.select_for_update().filter(appliance=locked, until__isnull=True).first()
        # The connection the spec was fetched from (the pin) must be the one in place now, under the locks.
        if (locked.remove_requested_at is not None or binding is None or binding.install_id != install_id
                or pin is None or bindings.current_pin(locked) != pin
                or _mapping_stamp(locked, spec, pin) != stamp or not bindings.live(binding.install, pin.image)
                or locked_install is None or not bindings.identity_ok(locked_install, served or [], need=True)):
            raise bindings.Stale()
        mapping = Mapping.objects.select_for_update().filter(appliance=locked).first() or Mapping(appliance=locked)
        if data.get("clear_key"):
            vault.delete_secret(worker.VAULT_OWNER, secret)
            key_set = False
        elif data.get("esphome_key", ""):
            vault.set_secret(worker.VAULT_OWNER, secret, data.get("esphome_key", "").strip(), user=request.user)
            key_set = True
        mapping.esphome_host, mapping.esphome_port = host, port
        mapping.esphome_key_secret = secret if key_set else ""
        mapping.ha_instance, mapping.ha_device = instance or "", device_id
        mapping.roles = {r["id"]: {"ha_entity": r["entity"], "esphome_object_id": r["object_id"]}
                         for r in roles if r["entity"]}
        mapping.spec = spec.to_dict()
        mapping.version += 1
        mapping.approved_at, mapping.approved_by = timezone.now(), request.user
        mapping.source, mapping.alive_at, mapping.source_down_since = "", None, None
        mapping.role_seen, mapping.last_error, mapping.device_info = {}, "", {}
        mapping.save()
        binding.spec_digest = bindings.spec_digest(mapping.spec)
        binding.sources = bindings._sources(locked)
        binding.save(update_fields=["spec_digest", "sources"])
    return key_set


# -- Controls (plan §7) -------------------------------------------------------------------------------

MAX_OFFSET = 2000


def _body(request):
    import json

    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _label(user):
    return (user.get_full_name() or user.first_name or user.username or "")[:80]


def _controls_of(key):
    appliance = Appliance.objects.filter(key=key).prefetch_related("values").first()
    if appliance is None:
        raise Http404("no such appliance")
    return appliance


@staff_page
def controls_json(request, key):
    from .control import ui

    return JsonResponse({"controls": ui.section(_controls_of(key))})


@staff_page
@require_POST
def controls_send(request, key):
    """Stage, then Set (§7.2): accept one command and return at once with its first state. Nothing
    here waits for the device; the page polls ``controls.json``."""
    from .control import pipeline, ui
    from .models import ControlOverride

    appliance = _controls_of(key)
    data = _body(request)
    if data is None or not isinstance(data.get("control"), str):
        return JsonResponse({"error": "bad request"}, status=400)
    request_id = data.get("request_id")
    if request_id is not None and not (isinstance(request_id, str) and 0 < len(request_id) <= 64
                                       and request_id.isprintable()):
        return JsonResponse({"error": "bad request id"}, status=400)
    try:
        cmd = pipeline.accept(appliance, data["control"], data.get("value"), user=request.user, via="screen",
                              origin="ui", request_id=request_id, force=data.get("force") is True,
                              label=_label(request.user),
                              override_how=ControlOverride.SET_BACK if data.get("set_back") is True else None)
    except Appliance.DoesNotExist:
        raise Http404("no such appliance")
    appliance = _controls_of(key)
    return JsonResponse({"command": results.to_dict(cmd, appliance, device=ui.device(appliance)),
                         "controls": ui.section(appliance)})


@staff_page
@require_POST
def controls_keep(request, key):
    """"Keep <value>" on the override banner (§7.5). The banner sends the override it showed; if that
    one is no longer live (another screen acted), nothing changes and the page refreshes."""
    from .control import policy, ui

    appliance = _controls_of(key)
    data = _body(request)
    if (data is None or not isinstance(data.get("control"), str) or type(data.get("override")) is not int
            or "reported" not in data):
        return JsonResponse({"error": "bad request"}, status=400)
    kept = policy.keep(appliance.pk, data["control"], data["override"], data["reported"], request.user)
    return JsonResponse({"kept": kept, "controls": ui.section(_controls_of(key))})


@staff_page
def changes_json(request, key):
    """The next page of the Changes list (§7.6)."""
    from .control import ui

    try:
        offset = min(max(0, int(request.GET.get("offset", "0"))), MAX_OFFSET)
    except ValueError:
        offset = 0
    rows, more = ui.changes(_controls_of(key), offset=offset)
    return JsonResponse({"rows": rows, "more": more})


@staff_page
@require_POST
def control_allow(request, key):
    """Settings → Connectors: the hold "Allow control of <name>" (§7.7).

    The hold posts by fetch and reads the reply with hubReply: JSON ``{ok, next}``, where ``next``
    is the page that shows the outcome (the flash below). A plain form post gets the redirect."""
    from hub_settings.views import wants_json

    from .control import common, gate, policy

    appliance = _posted_appliance(request, key)
    back = reverse("appliances_connectors")
    ok = False
    if appliance is not None:
        # The write gate is the in-hub transport's; a connector appliance doesn't need it (H2 §2).
        if common.transport_for(appliance) == common.INHUB and not gate.is_open():
            _flash(request, control_err=appliance.name, control_why="control is off for this hub")
        else:
            try:
                policy.approve(appliance.pk, request.user)
                _flash(request, control_on=appliance.name)
                ok = True
            except policy.NotApprovable as exc:
                _flash(request, control_err=appliance.name, control_why=str(exc))
        back += f"#appliance-{appliance.key}"
    if wants_json(request):
        return JsonResponse({"ok": ok, "next": back})
    return redirect(back)


@staff_page
@require_POST
def connector_guests(request, app_id):
    """Settings → Connectors: the switch "Guests can see its appliances" (M8 plan §2.5).

    The form names the install it was drawn for (``pk``) and the wanted state (``on`` = "1" or "0"),
    never a toggle, so a stale page or a double post can't flip it the wrong way, and a page drawn for an
    install that has since been replaced (reinstall: a new pk) changes nothing. An enable also names the
    publisher the page showed (``publisher``): one drawn before a publisher change on the same pk is refused
    (``guests_stale``) and the card is drawn again as it is now. A disable is taken however stale. Every
    outcome comes back to its note (``#guests-note``), which sits clear of the fixed navbar."""
    from broker.remote import is_connector
    from hub import guest_access

    back = reverse("appliances_connectors")
    try:
        pk = int(request.POST.get("pk", ""))
    except ValueError:
        pk = None
    install = AppInstall.objects.filter(pk=pk, app_id=app_id).first() if pk is not None else None
    # M5: what the Connectors page lists (``_connector_installs``), with or without pages of its own.
    if install is None or not is_connector(install.manifest):
        from broker import names

        _flash(request, gone=names._clean(names._catalog_app(app_id, None).get("name")) or "That connector")
        return redirect(back + "#guests-note")
    on = request.POST.get("on") == "1"
    name = _install_name(install)
    try:
        guest_access.share_connector(install.pk, on, by=request.user.get_username(),
                                     expect_publisher=request.POST.get("publisher", "") if on else None)
    except guest_access.NotEligible:
        _flash(request, guests_err=name)
    except guest_access.Stale:
        _flash(request, guests_stale=name)
    else:
        _flash(request, **({"guests_on": name} if on else {"guests_off": name}))
    return redirect(back + "#guests-note")


@staff_page
@require_POST
def control_off(request, key):
    """Settings → Connectors: "Turn off control" (a plain tap, §7.7)."""
    from .control import policy

    appliance = _posted_appliance(request, key)
    back = reverse("appliances_connectors")
    if appliance is None:
        return redirect(back)
    policy.revoke(appliance.pk, request.user)
    _flash(request, control_off=appliance.name)
    return redirect(back + f"#appliance-{appliance.key}")
