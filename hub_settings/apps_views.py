"""Settings -> Apps: what's installed, the store, installing, and managing an app.

Container apps come from the catalog and run under the supervisor; in-process
apps (built in to this hub's image) are listed but can't be managed here.
Installs and updates run as background jobs (:mod:`broker.jobs`); the pages
refresh themselves while one runs.
"""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_POST

from broker import catalog, contracts, grants, ha_policy, jobs, leases, names, services, shares, supervisor
from broker.models import AppInstall, AuditEntry, ShareBlob, ShareGrant
from hub.modes import plugins

from . import ha as ha_config, resources
from .resources import DEFAULT_MEMORY_MB, budget_mb
from .views import _icon, _label, _render, _settings_url, _version, saved_redirect, staff_page, wants_json

log = logging.getLogger(__name__)

LOG_LINES = 200
MB = 1024 * 1024
UPDATED_FOR = timedelta(days=7)
# Joins parts of a list row's line. The no-break space after the dot keeps it with
# the next part, so a wrapped line never ends with a dot.
SEP = " \u00b7\u00a0"

LIFECYCLES = {"always": "always on", "on_demand": "starts when opened"}

# (prefix, icon, title, detail-or-None); detail None shows what follows the prefix.
PERMISSIONS = (
    ("ha.read:", "fa-house", "Read Home Assistant", None),
    ("ha.call:", "fa-sliders", "Control Home Assistant", None),
    ("speakers", "fa-volume-high", "Announce on speakers", ""),
    ("alerts", "fa-bell", "Show alerts on the hub", ""),
    ("media", "fa-photo-film", "Upload media", ""),
    ("displays.read", "fa-desktop", "See which screens are checking in", ""),
    ("stays.read", "fa-suitcase-rolling", "See who is staying at the lodge", ""),
    ("tools", "fa-robot", "Use other apps' assistant tools", ""),
    ("assistant.control", "fa-microphone", "Turn the voice assistant on or off", ""),
    ("notify.phone", "fa-mobile-screen-button", "Send notifications to the admin's phone", ""),
    ("prefs.read", "fa-heart", "Read the household's preferences in admin conversations", ""),
    ("events.subscribe:", "fa-tower-broadcast", "Listen to hub events", None),
    ("events.publish:", "fa-paper-plane", "Send hub events", None),
)

NETWORK_INFO = {
    "none": None,
    "outbound": ("fa-globe", "Internet access", "Can reach the internet, not your local network"),
    "lan": ("fa-network-wired", "Local network", "Can reach devices on your local network"),
}


def describe(permission, reads=None):
    """``{icon, title, detail}`` for a permission string.

    A ``reads:<contract>`` also gets ``why`` (from ``reads``, the app's
    ``{contract: why}``), ``provided`` (who provides it here), ``personal``
    and ``grantable``. An appliance grant gets ``grantable`` and ``control``."""
    if contracts.is_read(permission):
        return _describe_read(permission, reads or {})
    if permission.startswith("ha.call:"):
        from bdh_sdk import ha_scope

        if ha_scope.is_legacy_call(permission):
            return {"icon": "fa-sliders", "title": "Control anything in Home Assistant", "detail": ""}
        return {"icon": "fa-sliders", "title": "Control Home Assistant", "detail": "only what's listed"}
    if _appliance_perm(permission) is not None:
        return _describe_appliance(permission)
    if permission in OWN_PERMS:
        return {**OWN_APPLIANCES, "info": True}
    for prefix, icon, title, detail in PERMISSIONS:
        if permission == prefix or (prefix.endswith(":") and permission.startswith(prefix)):
            if detail is None:
                rest = permission[len(prefix):]
                detail = "everything" if rest in ("*", "#") else rest
            return {"icon": icon, "title": title, "detail": detail}
    return {"icon": "fa-key", "title": permission, "detail": ""}


def _providers(contract):
    """"Currently provided by: …" for the installed allowed providers of ``contract``."""
    names = [_app_name(r) for r in AppInstall.objects.filter(app_id__in=contract.allowed_providers)
             .order_by("app_id")]
    return f"Currently provided by: {', '.join(names)}" if names else "No app provides this yet."


def _describe_read(permission, reads):
    cid = contracts.contract_of(permission) or permission[len(contracts.READS):]
    contract = contracts.get(cid)
    why = reads.get(cid) or ""
    if contract is None:
        return {"icon": "fa-database", "title": f"Read {cid}", "why": why, "personal": False,
                "detail": "This hub doesn't know this kind of data, so it can't be turned on.",
                "provided": "", "grantable": False}
    return {"icon": "fa-database", "title": "Read " + contract.title[:1].lower() + contract.title[1:],
            "detail": contract.description, "why": why, "provided": _providers(contract),
            "personal": contract.sensitivity == contracts.PERSONAL, "grantable": True}


APPLIANCE_ROWS = {
    "read": ("fa-plug", "See appliances", ""),
    "history": ("fa-chart-line", "See appliance history", ""),
    "control": ("fa-sliders", "Control appliances",
                "Each appliance also needs Allow control in Settings → Connectors."),
}
OWN_APPLIANCES = {"icon": "fa-plug", "title": "Its own appliances",
                  "detail": "Reads and changes the appliances it connects. "
                            "Changes need Allow control in Settings → Connectors."}
UNKNOWN_APPLIANCE = "This hub doesn't know this kind of appliance, so it can't be turned on."
#: On a third-party app's Control appliances row (never its publisher's name: the app declares that).
THIRD_PARTY = "Third-party app, not one of the hub's own."
THIRD_PARTY_SHORT = "Third-party app"


def _third_party(record=None, entry=None):
    """Whether the app isn't from the hub's verified first-party publisher (a missing or unverifiable
    publisher counts as third-party): an installed ``record`` as admitted, else a catalog ``entry``."""
    from appliances.control import policy

    if record is not None:
        return not policy.first_party(record)
    return (catalog.publisher_of(entry) or "") not in tuple(getattr(settings, "FIRST_PARTY_PUBLISHERS", ()))


def _appliance_perm(permission):
    """``(op, contract, control)`` of an ``appliances.read|history|control:`` grant, else None."""
    from bdh_sdk.plugins import parse_appliance_permission

    if not isinstance(permission, str) or not permission.startswith("appliances."):
        return None
    return parse_appliance_permission(permission)


def _type_title(contract):
    """The type's name as the Connectors picker shows it ("Water heater")."""
    return contract.title or contract.id


def _describe_appliance(permission):
    """A row for an appliance grant (UX: never raw ids or "owner")."""
    from bdh_sdk import appliance_contracts

    from appliances.control.common import contract_of

    op, cid, control = _appliance_perm(permission)
    icon, title, note = APPLIANCE_ROWS[op]
    row = {"icon": icon, "title": title, "note": note, "control": op == "control", "grantable": True}
    if cid == "*":
        tender = sorted(_type_title(c) for c in appliance_contracts.BASE.values()
                        if (getattr(c, "sensitivity", "normal") or "normal") != "normal")
        row["detail"] = "All appliances except " + ", ".join(tender) if tender else "All appliances"
        return row
    contract = contract_of(cid)
    if contract is None:
        return {**row, "detail": UNKNOWN_APPLIANCE, "grantable": False}
    name = _type_title(contract)
    if op != "control":
        row["detail"] = name
        return row
    controls = contract.controls or {}
    names = list(controls) if control in (None, "*") else [control]
    if any(n not in controls for n in names):
        return {**row, "detail": UNKNOWN_APPLIANCE, "grantable": False}
    labels = [(controls[n].label or n.replace("_", " ")).lower() for n in names]
    row["detail"] = f"{name}: {', '.join(labels)}" if labels else name
    return row


def _toggled(permission):
    """Asked for one by one on the review card: reads and appliance grants."""
    return contracts.is_read(permission) or _appliance_perm(permission) is not None


#: A connector's own-binding permissions: one info row, no switch (it is what the app is for).
OWN_PERMS = ("appliances.report", "appliances.register")


def _reads_of(record=None, entry=None):
    """``{contract: why}`` from a catalog entry and/or an install's manifest."""
    out = contracts.manifest_reads(record.manifest) if record is not None else {}
    out.update({k: v for k, v in contracts.manifest_reads(entry).items() if v})
    return out


APPLIANCE_ORDER = {"read": 0, "history": 1, "control": 2}  # riskiest last, on every screen


def _in_order(permissions):
    """``permissions`` with the appliance grants kept together where the first one is, as See,
    See history, then Control; everything else keeps its place."""
    permissions = list(permissions)
    ops = [_appliance_perm(p) for p in permissions]
    first = next((i for i, op in enumerate(ops) if op is not None), None)
    return [p for _, p in sorted(
        enumerate(permissions),
        key=lambda ip: (first, APPLIANCE_ORDER.get(ops[ip[0]][0], 3), ip[0]) if ops[ip[0]] is not None
        else (ip[0], -1, ip[0]))]


def _perm_rows(permissions, reads, on=None, third_party=False):
    """Permission rows for the install and update screens: personal reads and
    reads this hub can't grant start off. ``third_party``: the app isn't from the hub's verified
    publisher, so its Control appliances row says so (information only; nothing else changes)."""
    rows = []
    for p in _in_order(permissions):
        d = describe(p, reads)
        if third_party and d.get("control") and _appliance_perm(p) is not None:
            d = {**d, "third_party": THIRD_PARTY}
        default = d.get("grantable", True) and not d.get("personal") and not d.get("control")
        checked = on(p) if on else default
        merged = next((r for r in rows if d.get("info") and r.get("info") and r["title"] == d["title"]), None)
        if merged is not None:
            # One own-appliances row for report and register, but each is still submitted (r1 M8).
            if checked and p not in merged["values"]:
                merged["values"].append(p)
            continue
        on_ = checked and d.get("grantable", True)
        rows.append({"value": p, "on": on_, **d, "values": [p] if on_ else []})
    return rows


def _readers_of_provider(app_id):
    """For a provider: ``[{contract, title, granted: [names], declined: [names]}]`` of
    the installed apps asking to read a contract ``app_id`` may provide."""
    out = []
    installs = [r for r in AppInstall.objects.exclude(app_id=app_id).order_by("app_id")]
    for contract in contracts.REGISTRY.values():
        if not contract.allows(app_id):
            continue
        perm = contracts.permission(contract.id)
        asked = [r for r in installs if perm in (r.requested_permissions or ())]
        if not asked:
            continue
        out.append({"contract": contract.id, "title": contract.title[:1].lower() + contract.title[1:],
                    "granted": [_app_name(r) for r in asked if perm in r.grants],
                    "declined": [_app_name(r) for r in asked if perm not in r.grants]})
    return out


def _short(permissions, ha_count=None, third_party=False):
    """One line summarising granted permissions; limited Home Assistant
    control as "Controls 47 things in Home Assistant" (``ha_count``). ``third_party``: "Third-party app"
    follows Control appliances."""
    seen = []
    for p in _in_order(permissions):
        d = describe(p)
        if p.startswith("ha.call:") and d["title"] == "Control Home Assistant":
            text = ("Controls nothing in Home Assistant yet" if ha_count == 0
                    else f"Controls {ha_count} thing{'s' if ha_count != 1 else ''} in Home Assistant"
                    if ha_count is not None else "Controls things in Home Assistant")
        else:
            # Appliance rows (and the own-appliances info row) by title alone; their details are on the sheet.
            bare = d.get("info") or _appliance_perm(p) is not None
            text = d["title"] + (f" ({d['detail']})" if d.get("detail") and not bare else "")
        if text not in seen:
            seen.append(text)
            if third_party and d.get("control") and _appliance_perm(p) is not None:
                seen.append(THIRD_PARTY_SHORT)
    return " · ".join(seen) or "None"


def _catalog():
    """The cached catalog; a stale one is refreshed in the background."""
    try:
        return catalog.get_cached()[0]
    except catalog.CatalogError as exc:
        log.warning("catalog: %s", exc)
        return None


def _meta(app_id, data, spec=None, manifest=None):
    """Name, description and icon for an app, installed or not (``broker.names``)."""
    entry = catalog.app(app_id, data) or {}
    return {"name": names.app_name(app_id, spec=spec, manifest=manifest, data=data),
            "description": entry.get("description") or "",
            "icon": names.app_icon(app_id, spec=spec, manifest=manifest, data=data)}


def _spec(app_id):
    return next((s for s in plugins() if s.id == app_id), None)


def _live(app_id):
    """Supervisor view + memory for one app; {} when the supervisor can't say."""
    out = {}
    try:
        out = supervisor.get_app(app_id) or {}
        if out.get("running"):
            out["memory_bytes"] = (supervisor.stats(app_id) or {}).get("memory_bytes")
    except supervisor.SupervisorError as exc:
        out = {"unreachable": str(exc)}
    return out


def _live_all(app_ids):
    if not app_ids or not supervisor.enabled():
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(app_ids))) as pool:
        return dict(zip(app_ids, pool.map(_live, app_ids)))


def app_state(record, live):
    """One word for where an installed container app is, from the supervisor's view ``live``:
    ``unknown``, ``install_failed``, a supervisor status word (``installing``, ``upgrading``...),
    ``finishing_install``, ``running``, ``crashed``, ``sleeping`` (an on-demand app that isn't running,
    as expected) or ``stopped``. Settings → Apps and the MCP tools both use it, so they never disagree."""
    if "unreachable" in live:
        return "unknown"
    state = live.get("status")
    if state == "failed" and live.get("rebuild_failed"):
        state = "installed"  # a failed new build: the previous one is still there (the row says so)
    if state == "failed":
        return "install_failed"
    if state and state != "installed":
        return state
    if not record.enabled:
        return "finishing_install"
    running = live.get("running")
    if running is None and live.get("container_status"):
        running = live["container_status"] == "running"
    if running:
        return "running"
    if live.get("failures"):
        return "crashed"
    if (live.get("lifecycle") or record.lifecycle) == "on_demand":
        return "sleeping"
    return "stopped"


_STATE_DOTS = {"unknown": ("", "Unknown"), "install_failed": ("r", "Install failed"),
               "finishing_install": ("y", "Finishing install"), "running": ("g", "Running"),
               "crashed": ("r", "Crashed · retrying"), "sleeping": ("y", "Sleeping"), "stopped": ("", "Stopped")}


def _status(record, live, job):
    """``(colour, text)`` for the status dot."""
    if job and job["state"] == jobs.RUNNING:
        return "y", job["label"] + "…"
    if job and job["state"] == jobs.FAILED:
        return "r", f"{job['label']} failed"
    state = app_state(record, live)
    # A supervisor status word, not an id.
    return _STATE_DOTS.get(state) or ("y", state.replace("_", " ").capitalize())  # id-ok


def _live_fields(record, live, job):
    """Status and memory for a row, from the supervisor's ``live`` view."""
    limit = live.get("memory_mb") or record.memory_mb
    used = live.get("memory_bytes")
    used_mb = round(used / MB) if used else None
    dot, text = _status(record, live, job)
    return {"dot": dot, "status": text, "used_mb": used_mb, "limit_mb": limit,
            "pct": min(100, round(100 * used_mb / limit)) if used_mb and limit else 0}


def _row(record, data, view=None, listed=True):
    """A row without the supervisor's live status; the page fetches that
    afterwards. ``view`` (the supervisor's list entry, only from a supervisor
    that reports new builds) adds the offer of a new build of the version it
    runs (UI rule 22). Updates are offered against the live version (after a
    rollback the hub's record still names the one rolled back from); an app
    pinned there gets no update in the Apps list (``listed``), only on its
    Manage page."""
    spec = _spec(record.app_id)
    meta = _meta(record.app_id, data, spec=spec, manifest=record.manifest)
    job = jobs.get(record.app_id)
    if job and job["state"] in (jobs.RUNNING, jobs.FAILED):
        dot, text = _status(record, {}, job)
    else:
        dot, text = "", ""
    version = (view or {}).get("installed_version") or record.version
    pinned = bool((view or {}).get("pinned"))
    held = pinned and listed
    update = services.update_available(record, data, version=version) if data and not held else None
    extra = services.widened(record, update) if update else {}
    offer = services.rebuild_offer(record, view, data) if data and view and not held else None
    failed = (view or {}).get("rebuild_failed") or {}
    build_failed = bool(offer and failed.get("image") and failed.get("image") == view.get("catalog_image"))
    return {
        "id": record.app_id, "label": meta["name"], "img": meta["icon"], "version": version,
        "lifecycle": LIFECYCLES.get(record.lifecycle, ""), "lan": record.approved_network == "lan",
        "dot": dot, "status": text, "busy": bool(job and job["state"] == jobs.RUNNING),
        "beta": catalog.is_beta(_catalog_entry(record.app_id, version, data)),
        "update": update["version"] if update else "",
        "update_beta": catalog.is_beta(update),
        "approval": bool(extra), "asks": _asks(extra),
        # A new build of the running version: the row's Update when there's no newer version.
        "build": offer["version"] if offer else "",
        "update_kind": services.NEW_VERSION if update else (services.NEW_BUILD if offer else ""),
        "update_failed": build_failed,
        "retry": bool(offer and (build_failed or (view or {}).get("status") == "failed")),
        "pinned": pinned,
        "updated": _recently_updated(record),
        "manage_url": reverse("hub_settings_app_manage", args=[record.app_id]),
        "ha_flag": _ha_flag(record),
    }


def _ha_limits_off():
    from broker import ha_policy

    try:
        return ha_policy.mode() == "off"
    except Exception:
        return False


def _ha_flag(record):
    from . import ha_access

    try:
        return ha_access.list_flag(record)
    except Exception:
        log.exception("Home Assistant flag for %s", record.app_id)
        return None


def _asks(extra):
    """One line naming what an update would newly get, e.g. "Show alerts on the hub · Local network"."""
    parts = [describe(p)["title"] for p in extra.get("permissions", ())]
    if extra.get("network") in NETWORK_INFO and NETWORK_INFO[extra["network"]]:
        parts.append(NETWORK_INFO[extra["network"]][1])
    parts += [f"Helper service: {c}" for c in extra.get("companions", ())]
    return SEP.join(dict.fromkeys(parts))


def _recently_updated(record):
    changed = record.version_changed
    return bool(changed and timezone.now() - changed < UPDATED_FOR)


def _catalog_entry(app_id, version, data):
    """The catalog's entry for ``app_id`` at ``version`` (usable here or not), or None."""
    if data is None:
        return None
    app = catalog.app(app_id, data) or {}
    for entry in app.get("versions") or ():
        if isinstance(entry, dict) and entry.get("version") == version:
            return entry
    return None


def _changelog(record, data):
    """Release notes for the installed version, from the catalog."""
    entry = _catalog_entry(record.app_id, record.version, data)
    return _notes(entry)


def _notes(entry):
    return str(entry.get("changelog") or "").strip() if entry else ""


def _container_records():
    return list(AppInstall.objects.filter(runtime=AppInstall.CONTAINER).order_by("app_id"))


def _builtin_rows(skip):
    rows = []
    for spec in getattr(settings, "HUB_PLUGINS", ()):
        if spec.id in skip:
            continue
        rows.append({"id": spec.id, "label": _label(spec), "img": _icon(spec), "version": _version(spec),
                     "builtin": True, "settings_url": _settings_url(spec)})
    return rows


def _tabs(active):
    return [{"label": "Installed", "url": reverse("hub_settings_apps"), "on": active == "installed"},
            {"label": "Store", "url": reverse("hub_settings_store"), "on": active == "store"}]


def _leftover_card(data):
    """The Leftover data card: None (not shown), or its status and rows with names and icons."""
    listing = services.leftover_data()
    if listing.status == "hidden" or (listing.status == "ok" and not listing.rows):
        return None
    rows = [{**r, "label": names.app_name(r["app_id"], data=data), "img": names.app_icon(r["app_id"], data=data),
             "url": reverse("hub_settings_leftover_delete", args=[r["app_id"]])} for r in listing.rows]
    return {"status": listing.status, "rows": rows}


def _connection_marks():
    """(app ids with something to check in Talks to, whether the name-lookup note shows)."""
    try:
        from egress import notices
        from egress.models import EgressState

        return notices.marked_apps(), EgressState.get().dns_state == "leak"
    except Exception:  # noqa: BLE001 - the Apps list still works
        log.exception("connection report marks unavailable")
        return set(), False


def _reporting_on():
    try:
        from egress.models import EgressState

        return EgressState.get().reporting
    except Exception:  # noqa: BLE001 - the Apps list still works
        log.exception("connection report switch unavailable")
        return None


@staff_page
def installed(request):
    data = _catalog()
    records = _container_records()
    views = services.views_by_id() if data is not None and records else None
    rows = [_row(r, data, (views or {}).get(r.app_id)) for r in records]
    marked, dns_leak = _connection_marks()
    for r in rows:
        r["check"] = r["id"] in marked
    builtin = _builtin_rows({r.app_id for r in records})
    approval = [r for r in rows if r["update"] and r["approval"]]
    return _render(request, "hub_settings/apps.html", "apps",
                   tabs=_tabs("installed"), rows=[r for r in rows if r not in approval],
                   approval=approval, builtin=builtin, leftover_error={"status": "error"},
                   leftover_checking={"status": "checking"},
                   total=len(rows) + len(builtin), resources=resources.snapshot(records),
                   updates=sum(1 for r in rows if not r["busy"]
                               and ((r["update"] and not r["approval"]) or (r["build"] and not r["update"]))),
                   busy=any(r["busy"] for r in rows) or jobs.running("*"),
                   enabled=supervisor.enabled(), catalog_ok=data is not None,
                   data_unconfirmed=request.GET.get("data_unconfirmed", "")[:80], dns_leak=dns_leak,
                   egress_reporting=_reporting_on(), show_reports=bool(records),
                   ha_limits_off=_ha_limits_off())


@staff_page
def leftover(request):
    """The Leftover data card, fetched by the Apps page after it loads (the page itself never
    waits on the app manager). Empty when there is nothing to show."""
    response = render(request, "hub_settings/_leftover_card.html", {"leftover": _leftover_card(_catalog())})
    response["X-Leftover-Card"] = "1"  # the page inserts only this, never a sign-in page it was sent to
    return response


@staff_page
def installed_live(request):
    """Status and memory for every installed app (the Apps page fills these in)."""
    records = _container_records()
    live = _live_all([r.app_id for r in records])
    apps = {r.app_id: _live_fields(r, live.get(r.app_id, {}), jobs.get(r.app_id)) for r in records}
    capacity = resources.snapshot(records)
    return JsonResponse({"apps": apps, "used_mb": sum(a["used_mb"] or 0 for a in apps.values()),
                         "budget_mb": capacity["allocation"]["budget_mb"], "resources": capacity})


@staff_page
@require_POST
def memory_budget(request):
    try:
        resources.save_budget(request.POST.get("memory_budget_mb"), _container_records(), user=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "App memory budget saved. It takes effect immediately; no restart is needed.")
    return redirect("hub_settings_apps")


@staff_page
def store(request):
    data = _catalog()
    have = {r.app_id for r in AppInstall.objects.all()} | {s.id for s in plugins()}
    ha_ready = bool(ha_config.instances())
    apps = []
    for app_id, entry in sorted(catalog.apps(data).items(),
                                key=lambda kv: names.app_name(kv[0], data=data).lower()):
        if app_id in have:
            continue
        usable = [v for v in catalog.versions(app_id, data) if v.get("hub_api") == catalog.hub_api()]
        if not usable:
            continue
        newest = usable[0]
        meta = _meta(app_id, data)
        apps.append({"id": app_id, "name": meta["name"], "description": meta["description"],
                     "icon": meta["icon"], "version": newest["version"],
                     "beta": catalog.is_beta(newest),
                     "lan": newest.get("network") == "lan",
                     "no_ha": not ha_ready and grants.needs_ha(newest.get("permissions")),
                     "url": reverse("hub_settings_store_app", args=[app_id])})
    return _render(request, "hub_settings/store.html", "apps", tabs=_tabs("store"), apps=apps,
                   enabled=supervisor.enabled(), catalog_ok=data is not None)


def _fits(entry):
    """Whether ``entry``'s memory limit fits in what's left of the app budget."""
    used = resources.allocated_mb(_container_records())
    return (entry.get("memory_mb") or DEFAULT_MEMORY_MB) <= budget_mb() - used


NO_ROOM = ("This app's memory allowance exceeds the remaining app budget, not the free disk space. "
           "Adjust the app memory budget in Settings > Apps, or uninstall another app.")
NO_HA = "This app works through Home Assistant. Set it up under Settings › Home Assistant first."


def _missing_ha(permissions):
    """Whether the app needs Home Assistant and this hub has none set up."""
    return grants.needs_ha(permissions) and not ha_config.instances()


@staff_page
def store_app(request, app_id):
    data = _catalog()
    if catalog.app(app_id, data) is None:
        raise Http404("no such app")
    if AppInstall.objects.filter(app_id=app_id).exists():
        return redirect("hub_settings_app_manage", app_id)
    refusal, refusal_kind = "", ""
    try:
        entry = services._entry(app_id, None)
    except (catalog.CatalogError, services.ServiceError) as exc:
        entry = _needs_newer_hub(app_id, data)
        if entry is None:
            messages.error(request, str(exc))
            return redirect("hub_settings_store")
        name = names.app_name(app_id)
        refusal, refusal_kind = (f"This version of {name} needs a newer hub. The hub updates itself; "
                                 f"{name} can be updated after that."), "newer"
    if not refusal and services._unlimited_refused(entry):
        refusal, refusal_kind = (f"This version of {names.app_name(app_id)} can control anything in "
                                 f"Home Assistant, which this hub no longer allows, so it can't be installed."), "unlimited"
    want = services.requested(entry)
    no_ha = _missing_ha(want["permissions"])
    if request.method == "POST" and refusal:
        messages.error(request, refusal)
        return redirect("hub_settings_store_app", app_id)
    if request.method == "POST":
        if not supervisor.enabled():
            messages.error(request, "App containers aren't set up on this hub.")
            return redirect("hub_settings_store")
        if not _fits(entry):
            messages.error(request, NO_ROOM)
            return redirect("hub_settings_store_app", app_id)
        if no_ha:
            messages.error(request, NO_HA)
            return redirect("hub_settings_store_app", app_id)
        chosen = [p for p in request.POST.getlist("perm") if p in want["permissions"] and contracts.grantable(p)
                  and describe(p).get("grantable", True)]
        # Home Assistant lines: one toggle per fixed line, chosen lines always (§2.7).
        chosen += _ha_install_perms(want["permissions"], request.POST.getlist("haline"))
        try:
            # The sheet shows local network as required, so installing is the admin's LAN grant.
            record = services.install(app_id, entry["version"], permissions=chosen,
                                      allow_lan=want["network"] == "lan", wait=False,
                                      show_to_guests=request.POST.get("guests") == "on",
                                      # The scenes' reach as the screen showed it (UX §2.10).
                                      scene_seen=ha_policy.scene_seen(request.POST.getlist("scene_hash")),
                                      by=request.user.get_username())
        except (catalog.CatalogError, services.ServiceError, supervisor.SupervisorError) as exc:
            messages.error(request, f"Couldn't install: {exc}")
            return redirect("hub_settings_store_app", app_id)
        # finish adopts the lease install handed off, so nothing can uninstall
        # or update the app between the two.
        jobs.start(app_id, "Installing", services.finish, app_id, record.install_attempt,
                   lease_token=getattr(record, "lease_token", None))
        return redirect("hub_settings_app_manage", app_id)
    meta = _meta(app_id, data)
    ha_lines = _ha_install_lines(want["permissions"])
    return _render(request, "hub_settings/store_app.html", "apps", app=meta, app_id=app_id,
                   version=entry["version"], beta=catalog.is_beta(entry),
                   changelog=entry.get("changelog") or "", refusal=refusal, refusal_kind=refusal_kind, ha=ha_lines,
                   perms=_perm_rows([p for p in want["permissions"] if not _scoped_call(p)],
                                    _reads_of(entry=entry), third_party=_third_party(entry=entry)),
                   readers=_readers_of_provider(app_id),
                   network=NETWORK_INFO.get(want["network"]), lan=want["network"] == "lan",
                   companions=want["companions"], fits=_fits(entry), no_room=NO_ROOM,
                   memory_mb=entry.get("memory_mb") or DEFAULT_MEMORY_MB,
                   allocation=resources.snapshot(_container_records())["allocation"],
                   no_ha=no_ha, no_ha_text=NO_HA, enabled=supervisor.enabled(),
                   connector=_is_connector(catalog.app(app_id, data)))


def _needs_newer_hub(app_id, data):
    """The newest version of ``app_id`` that only needs a newer hub, or None."""
    for v in (catalog.app(app_id, data) or {}).get("versions") or ():
        if isinstance(v, dict) and catalog.compatible(v)[1] == catalog.NEEDS_HUB:
            return v
    return None


def _ha_install_lines(permissions):
    from . import ha_access

    if not any(_scoped_call(p) for p in permissions):
        return None
    try:
        return ha_access.install_lines(permissions)
    except Exception:
        log.exception("Home Assistant lines for the install screen")
        return None


def _ha_install_perms(permissions, lines):
    """The limited ha.call strings an install grants: the fixed lines (and
    scenes) the admin left on, each posted as its strings joined by spaces,
    and every chosen list (chosen after installing, §2.7)."""
    from bdh_sdk import ha_scope

    asked = {p for p in permissions if _scoped_call(p)}
    out = set()
    for value in lines:
        out |= {p for p in str(value).split() if p in asked}
    for p in asked:
        g = ha_scope.parse_call_grant(p)
        if g is not None and g.kind in ("pick", "approve"):
            out.add(p)
    return sorted(out)


def _is_connector(entry):
    """Whether a catalog app is a connector. The catalog doesn't say, so this
    goes by its repo; it only picks the install screen's GUESTS copy (a connector's
    manifest is what really keeps it from guests)."""
    return str((entry or {}).get("repo") or "").split("/")[-1].startswith("bdh-connector-")


def _record(app_id):
    record = AppInstall.objects.filter(app_id=app_id, runtime=AppInstall.CONTAINER).first()
    if record is None:
        raise Http404("no such app")
    return record


def _heal(record, live):
    """Finish an install the hub lost track of (it restarted mid-install)."""
    if (not record.enabled and live.get("status") == "installed" and not jobs.running(record.app_id)
            and not jobs.get(record.app_id) and not leases.busy(record.app_id)):
        jobs.start(record.app_id, "Finishing install", services.finish, record.app_id, record.install_attempt)


@staff_page
def manage(request, app_id):
    from appliances import bindings

    record = _record(app_id)
    live = _live(app_id) if supervisor.enabled() else {}
    _heal(record, live)
    data = _catalog()
    view = live if supervisor.enabled() and "unreachable" not in live \
        and supervisor.capabilities() == supervisor.NEW else None
    row = {**_row(record, data, view, listed=False), **_live_fields(record, live, jobs.get(app_id))}
    logs = ""
    if supervisor.enabled() and "unreachable" not in live:
        try:
            logs = supervisor.logs(app_id, lines=LOG_LINES)
        except supervisor.SupervisorError as exc:
            logs = f"(logs unavailable: {exc})"
    spec = _spec(app_id)
    job = jobs.get(app_id)
    granted = set(record.granted_permissions or ())
    reads = _reads_of(record, _catalog_entry(app_id, record.version, data))
    settings_url = _settings_url(spec) if spec else ""
    # The install screen's "nothing for guests" line: shown once, then gone (UX 7).
    note = jobs.take_note(app_id) if job and job.get("state") == jobs.DONE else ""
    build = (job or {}).get("info", {}).get("kind") == services.NEW_BUILD
    note_warn = False
    if build and job.get("state") == jobs.DONE and (job.get("info") or {}).get("outcome") == "unknown":
        # The app manager didn't reply: the amber note stays until what it
        # reports settles it, then the real result replaces it (#505, UX 1).
        # Only this job's own target settles it, and only into this job.
        settled = _settle_build(job["info"], view)
        if settled and jobs.set_info(app_id, expect_id=job.get("id"), outcome=settled):
            job = jobs.get(app_id)
            note = BUILD_DOWNLOAD.format(app=_app_name(record)) if settled == "failed" else ""
        elif settled:
            job, note = jobs.get(app_id), ""  # replaced meanwhile: its own state shows
            build = (job or {}).get("info", {}).get("kind") == services.NEW_BUILD
        else:
            note, note_warn = BUILD_UNCONFIRMED.format(app=_app_name(record)), True
    note_bad = bool(note and build and (job.get("info") or {}).get("outcome") == "failed")
    ha_card = _ha_card(record, row)
    on_card = {p for p in record.requested_permissions or () if _scoped_call(p)}
    third_party = _third_party(record=record)
    return _render(request, "hub_settings/app_manage.html", "apps", app=row, record=record, ha_card=ha_card,
                   appliances=[a.name for a in bindings.bound_to(record).order_by("name")],
                   uninstall=_uninstall_fields(record), publisher_note=_publisher_note(record),
                   job=job, note=note, note_bad=note_bad, note_warn=note_warn, guests=_guests_row(record),
                   error=(live.get("error") if live.get("status") == "failed" and not live.get("rebuild_failed")
                          else ""),
                   logs=logs, settings_url=settings_url,
                   perms=(rows := _perm_rows([p for p in record.requested_permissions or () if p not in on_card],
                                             reads, on=lambda p: p in granted, third_party=third_party)),
                   # Save only when a row has a switch (a connector's own-appliances row is information).
                   perms_switch=any(not r.get("info") for r in rows),
                   granted=sorted(granted & set(record.requested_permissions or ())),
                   reads_lines=_reads_lines(record, granted), read_by=_read_by(record),
                   summary=_short([p for p in record.requested_permissions or () if p in granted],
                                  ha_count=(ha_card or {}).get("count"), third_party=third_party),
                   network=NETWORK_INFO.get(record.approved_network),
                   changelog=_changelog(record, data),
                   sharing=_sharing(record), receives=_receives(record),
                   review=_review(record, data, row["version"]), done=_done(record, job, settings_url),
                   talks=_talks_to(request, record), types=_types(record, data))


def _change_detail(contract, change):
    """A line under an authority change saying what the control is: its label, and who may use it."""
    name = change[len("new control "):] if change.startswith("new control ") else change.partition(":")[0]
    c = contract.controls.get(name) if contract is not None else None
    if c is None:
        return ""
    label = c.label or name.replace("_", " ").capitalize()
    return f"{label} · {'guests can use it' if c.guest else 'not for guests'}"


def _types(record, data):
    """The "Appliance types it adds" card: the extensions the running build declares, and what of them
    waits for an admin (the strings admission logs), or None when it declares none and nothing holds it.
    A failure hides only the card."""
    from appliances import bindings, registry
    from bdh_sdk import appliance_contracts as ac

    try:
        hold = bindings.contract_hold(record, data)
        publisher = hold.publisher if hold else record.publisher
        try:
            declared = registry.declared(record.app_id, record.manifest, publisher)
        except registry.RegistryError:
            declared = []
        waiting = {cid: list(ch) for cid, ch in (hold.review if hold else ())}
        items = []
        for d in declared:
            c = d.contract
            base = ac.BASE.get(c.extends)
            items.append({"id": c.id, "title": c.title, "base": base.title if base else c.extends,
                          "changes": [{"text": ch, "detail": _change_detail(c, ch)} for ch in waiting.pop(c.id, ())]})
        for cid, changes in waiting.items():  # one the new build drops (its appliances follow their base type)
            old = registry.stored(cid)
            base = ac.BASE.get(old.extends) if old is not None else None
            items.append({"id": cid, "title": old.title if old is not None else cid,
                          "base": base.title if base else "", "dropped": True,
                          "changes": [{"text": ch, "detail": _change_detail(old, ch)} for ch in changes]})
        if not items and not (hold and hold.refused):
            return None
        return {"items": items, "pending": bool(hold and hold.review), "refused": hold.refused if hold else "",
                "token": bindings.hold_token(hold) if hold else "", "build": hold.image[-12:] if hold else ""}
    except Exception:  # noqa: BLE001 - the rest of the page still works
        log.exception("Appliance types card for %s", record.app_id)
        return None


def admin_post(view):
    """POST only, admins only: a signed-in non-admin gets 403, a signed-out visitor the sign-in page."""
    from functools import wraps

    from django.contrib.auth.views import redirect_to_login
    from django.http import HttpResponseForbidden

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not (request.user.is_active and request.user.is_staff):
            return HttpResponseForbidden("Admins only.")
        return view(request, *args, **kwargs)

    return require_POST(wrapped)


@admin_post
def manage_approve_types(request, app_id):
    """Approve the appliance types holding the build an app runs (the Manage page's Approve)."""
    from appliances import bindings

    record = _record(app_id)
    hold, outcome = bindings.approve_held(record, request.user, seen=request.POST.get("seen", ""))
    name = _app_name(record)
    if outcome == bindings.NOTHING:
        messages.info(request, f"Nothing is waiting for approval for {name}.")
    elif outcome == bindings.CHANGED:
        messages.error(request, f"What {name} asks for changed since this page loaded. Check it again.")
    elif outcome == bindings.REFUSED:
        messages.error(request, f"This build of {name} can't be approved: {hold.refused}")
    elif outcome in ("admitted", "unchanged", bindings.RETOKENED):
        messages.success(request, f"Approved. {name} can use its appliances now.")
    else:  # QUEUED, or HELD for a reason that isn't its types (the catalog can't vouch for the build yet)
        messages.success(request, f"Approved. {name} can use its appliances once the hub has checked "
                                  "this build; that happens on its own within a few minutes.")
    return redirect(reverse("hub_settings_app_manage", args=[app_id]))  # the message shows above the card


def _talks_to(request, record):
    """The Talks to card (connection report), or its load-error state."""
    from egress import report

    try:
        days = int(request.GET.get("range", report.DEFAULT_RANGE))
    except ValueError:
        days = report.DEFAULT_RANGE
    try:
        return report.card(record.app_id, _app_name(record), report.effective_network(record), days=days,
                           show_all=request.GET.get("all") == "1")
    except Exception:  # noqa: BLE001 - the rest of the page still works
        log.exception("Talks to card failed for %s", record.app_id)
        return {"state": "error", "app": _app_name(record)}


def _scoped_call(p):
    from bdh_sdk import ha_scope

    return isinstance(p, str) and p.startswith("ha.call:") and not ha_scope.is_legacy_call(p)


def _ha_card(record, row):
    """The Home Assistant card (hub_settings.ha_access), or None. A failure
    to build it (Home Assistant down is handled inside) hides only the card."""
    from . import ha_access

    try:
        data = _catalog()
        update = services.update_available(record, data, version=row.get("version")) if data else None
        limiting = bool(update) and not any(
            isinstance(p, str) and p.startswith("ha.call:") and not _scoped_call(p)
            for p in update.get("permissions") or ())
        return ha_access.card(record, limiting_update=limiting)
    except Exception:
        log.exception("Home Assistant card for %s", record.app_id)
        return None


def _settle_build(info, view):
    """What the app manager now reports about the job's build (``info``: its
    ``version``, target ``image`` and the ``failed_before`` marker seen when it
    started), when the hub didn't hear back: "updated" (that version runs
    that build), "failed" (a new failure of that build, not the one already
    shown before the attempt), or None (still running, or it can't say)."""
    target = str(info.get("image") or "").rsplit("@", 1)[-1]
    if not target or not isinstance(view, dict) or view.get("rebuild_target"):
        return None
    if (view.get("installed_version") or "") != (info.get("version") or ""):
        return None
    if str(view.get("image") or "").rsplit("@", 1)[-1] == target:
        return "updated"
    failed = view.get("rebuild_failed") or {}
    if str(failed.get("image") or "").rsplit("@", 1)[-1] == target and failed != (info.get("failed_before") or {}):
        return "failed"
    return None


def _guests_row(record):
    """The Manage page's DETAILS "Guests" row (UX 10), on every app's page:
    ``{value, link, locked}``. ``link`` goes to the app's row on What guests
    see; an app nothing can change has none (round 3, UX 1 and 3): a locked
    one (a connector, or nothing for guests) shows the lock, and the voice
    app follows the voice assistant switch on the home screen."""
    from hub import guest_access

    from .assistant_switch import VOICE_APP
    from .guests_views import describe

    if record.app_id == VOICE_APP:
        return {"value": "Follows the Voice assistant switch on the home screen", "link": "", "locked": False}
    row = describe(record)
    if row["connector"] or not row["eligible"]:
        return {"value": "Always needs sign-in", "link": "", "locked": True}
    value = "Shown" if record.app_id in guest_access.saved()[0] else "Hidden"
    return {"value": value, "link": f"{reverse('hub_settings_guests')}#app-{record.app_id}", "locked": False}


def _reads_lines(record, granted):
    """The consumer's granted contract reads, for "Reads: …" lines with Revoke."""
    out = []
    for p in record.requested_permissions or ():
        contract = contracts.get(contracts.contract_of(p))
        if contract is not None and p in granted:
            out.append({"value": p, "title": contract.title})
    return out


def _read_by(record):
    """``[{title, apps: [names], text}]``: who reads the contracts ``record`` provides."""
    installs = {r.app_id: r for r in AppInstall.objects.all()}
    out = []
    for contract in contracts.REGISTRY.values():
        names = [_app_name(installs[a]) for a in shares.readers(contract, record.app_id, installs)]
        if names:
            what = contract.title[:1].lower() + contract.title[1:]
            out.append({"title": contract.title, "apps": names,
                        "text": " ".join(f"{n} reads {what} from this app." for n in names)})
    return out


def _review(record, data, version=None):
    """The review card for an update that needs approval, or None."""
    entry = services.update_available(record, data, version=version) if data is not None else None
    if entry is None:
        return None
    extra = services.widened(record, entry)
    if not extra:
        return None
    want = services.requested(entry)
    items = [{**row, "new": True, "read": _toggled(row["value"])}
             for row in _perm_rows([p for p in extra.get("permissions", ()) if not _scoped_call(p)],
                                   _reads_of(record, entry), third_party=_third_party(entry=entry))]
    ha = None
    if any(isinstance(p, str) and p.startswith("ha.call:") for p in want["permissions"]):
        from . import ha_access

        try:
            ha = ha_access.update_lines(record, entry,
                                        new=[p for p in extra.get("permissions", ()) if _scoped_call(p)])
        except Exception:
            log.exception("Home Assistant lines for %s's update review", record.app_id)
    net = NETWORK_INFO.get(want["network"])
    if "network" in extra and net:
        items.append({"icon": net[0], "title": net[1], "detail": net[2], "new": True})
    elif services._rank(want["network"]) < services._rank(record.approved_network):
        old = NETWORK_INFO.get(record.approved_network)
        items.append({"icon": net[0] if net else "fa-ban", "title": net[1] + " only" if net else "No network access",
                      "detail": f"Less access than now: it no longer needs {old[1].lower()}" if old else "",
                      "less": True})
    items += [{"icon": "fa-cubes", "title": f"Helper service: {c}", "detail": "", "new": True}
              for c in extra.get("companions", ())]
    return {"version": entry["version"], "beta": catalog.is_beta(entry), "changelog": _notes(entry),
            "items": items, "ha": ha}


def _done(record, job, settings_url):
    """The "Updated" card after an update job finished, or None."""
    info = (job or {}).get("info") or {}
    if not job or job["state"] != jobs.DONE:
        return None
    if info.get("kind") == services.NEW_BUILD:
        return {"version": info.get("version"), "build": True} if info.get("outcome") == "updated" else None
    if info.get("version") != record.version:
        return None
    added = info.get("added") or []
    return {"version": record.version, "added": added,
            "settings_url": settings_url if info.get("approved") else ""}


def _back(app_id):
    return redirect("hub_settings_app_manage", app_id)


def _app_name(record):
    return names.install_name(record)


def _mb(size):
    return f"{size / (1024 * 1024):.1f} MB" if size >= 100 * 1024 else f"{max(1, round(size / 1024))} KB"


def _sharing(record):
    """The Sharing card: each share ``record`` declares, with a checkbox per app."""
    # Contract shares are granted by the readers' reads: permissions, never here.
    declared = [s for s in shares.declared(record.manifest) if not s["contract"]]
    if not declared:
        return []
    others = sorted((r for r in AppInstall.objects.filter(runtime=AppInstall.CONTAINER)
                     .exclude(app_id=record.app_id)), key=lambda r: _app_name(r).lower())
    grants = set(ShareGrant.objects.filter(provider=record.app_id).values_list("name", "consumer"))
    out = []
    for share in declared:
        rev = shares.latest(record.app_id, share["name"])
        size = 0
        if rev:
            size = sum(ShareBlob.objects.filter(owner=record.app_id, sha256__in={
                rev.main_sha.sha256, *(rev.attachments or {}).values()}).values_list("size", flat=True))
        apps = [{"id": r.app_id, "name": _app_name(r), "on": (share["name"], r.app_id) in grants,
                 "reads": share["type"] in shares.reads(r.manifest)} for r in others]
        out.append({**share, "revision": rev.revision if rev else 0, "updated": rev.created if rev else None,
                    "size": _mb(size) if rev else "", "attachments": len(rev.attachments or {}) if rev else 0,
                    "readers": [a for a in apps if a["reads"] or a["on"]],
                    "others": [a for a in apps if not a["reads"] and not a["on"]]})
    return out


def _receives(record):
    """``record``'s granted shares, for the read-only "Receives" line."""
    out = []
    installs = {r.app_id: r for r in AppInstall.objects.filter(
        app_id__in=ShareGrant.objects.filter(consumer=record.app_id).values("provider"))}
    for provider, name in ShareGrant.objects.filter(consumer=record.app_id).order_by("provider", "name") \
            .values_list("provider", "name"):
        install = installs.get(provider)
        share = shares.declaration(install, name)
        if share and not share["contract"]:
            out.append(f"{share['title']} (from {_app_name(install)})")
    return out


@staff_page
@require_POST
def manage_share_grant(request, app_id):
    """Check or uncheck an app on the Sharing card: grant or revoke one share."""
    record = _record(app_id)
    name, consumer = request.POST.get("share", ""), request.POST.get("consumer", "")
    share = shares.declaration(record, name)
    if share is None or share["contract"]:
        raise Http404("no such share")
    if consumer == app_id or not AppInstall.objects.filter(app_id=consumer, runtime=AppInstall.CONTAINER).exists():
        raise Http404("no such app")
    detail = json.dumps({"share": name, "consumer": consumer, "by": request.user.get_username()})
    if request.POST.get("on") == "on":
        ShareGrant.objects.get_or_create(consumer=consumer, provider=app_id, name=name,
                                         defaults={"granted_by": request.user.get_username()})
        AuditEntry.record(app_id, "shares.grant", True, detail)
    else:
        ShareGrant.objects.filter(consumer=consumer, provider=app_id, name=name).delete()
        AuditEntry.record(app_id, "shares.revoke", True, detail)
    return redirect(reverse("hub_settings_app_manage", args=[app_id]) + "#sharing")


@staff_page
@require_POST
def manage_restart(request, app_id):
    _record(app_id)
    try:
        supervisor.restart(app_id)
        messages.success(request, "Restarted.")
    except supervisor.SupervisorError as exc:
        messages.error(request, f"Couldn't restart: {exc}")
    return _back(app_id)


def _update(app_id, version, approve, permissions=None):
    services.update_to(app_id, version, approve=approve, permissions=permissions)


# A new build of the running version (UI rule 22, #505). Never "rebuild",
# "image" or "digest" in this text; the supervisor is "the hub's app manager".
BUILD_TOO_OLD = "Not updated: the hub's app manager needs updating first. {app} is unchanged."
BUILD_UNREACHABLE = "Not updated: the hub can't reach its app manager right now. {app} is unchanged."
BUILD_ASKS_MORE = "Not updated: this build asks for more access. {app} stays on its current build."
BUILD_DOWNLOAD = "Update failed: the download didn't finish. {app} is still on its previous build."
BUILD_VERIFY = "Update failed: the new build couldn't be verified. {app} is still on its previous build."
BUILD_LATER_TEXT = "Not updated. Try again later."
BUILD_REFUSED = {
    "needs_approval": BUILD_ASKS_MORE,
    "current": "Already up to date.",
    "upgrading": "An update is already running.",
    "version_pending": "An update is already running.",
    # Its catalog has a newer build than the one checked here: not retried;
    # the reloaded page offers the newer one.
    "digest_changed": ("Not updated: a newer build of {app} just came out. {app} is unchanged. "
                       "Update again to get it."),
    "image_mismatch": ("Not updated: a newer build of {app} just came out. {app} is unchanged. "
                       "Update again to get it."),
    "expect_image_required": BUILD_LATER_TEXT,
}
BUILD_LATER = BUILD_LATER_TEXT
BUILD_UNCONFIRMED = ("{app} may not have updated: the hub's app manager didn't reply. "
                     "Reload this page in a few minutes to check.")


def _update_build(app_id, name, by=""):
    """The Updating job for a new build: the outcome goes in the job's info
    and its one-time note, never the raw error (that's in the log and audit)."""
    job_id = (jobs.get(app_id) or {}).get("id")  # this worker's job (one runs per app)

    def attempt(snapshot):
        # What the worker actually sends replaces the POST's snapshot (#505
        # item 8): the catalog or the failure marker may have moved meanwhile.
        jobs.set_info(app_id, expect_id=job_id, **snapshot)

    try:
        services.update_build(app_id, by=by, on_attempt=attempt)
    except supervisor.Unsupported:
        _build_outcome(app_id, "refused", BUILD_TOO_OLD.format(app=name))
    except services.RebuildRefused as exc:
        _build_outcome(app_id, "refused", BUILD_REFUSED.get(exc.kind, BUILD_LATER).format(app=name))
    except services.InstallFailed as exc:
        text = BUILD_VERIFY if getattr(exc, "kind", "") == "verify" else BUILD_DOWNLOAD
        _build_outcome(app_id, "failed", text.format(app=name))
    except services.Busy:
        _build_outcome(app_id, "refused", BUILD_REFUSED["upgrading"])
    except services.OutcomeUnknown:
        # The request may be running: don't say "Not updated" (#505).
        _build_outcome(app_id, "unknown", BUILD_UNCONFIRMED.format(app=name))
    except supervisor.SupervisorError:
        _build_outcome(app_id, "refused", BUILD_UNREACHABLE.format(app=name))
    except (services.ServiceError, catalog.CatalogError) as exc:
        log.warning("%s: new build not installed: %s", app_id, exc)
        _build_outcome(app_id, "refused", BUILD_LATER)
    else:
        jobs.set_info(app_id, outcome="updated")


def _build_outcome(app_id, outcome, text):
    jobs.set_info(app_id, outcome=outcome)
    jobs.note(app_id, text)


def _start_build(request, record, to_list):
    """An admin's Update of the running version's new build. Refusals known
    before anything is sent show once, in place of the "Updating" toast."""
    name = _app_name(record)
    by = request.user.get_username()
    caps = supervisor.capabilities(fresh=True)
    if caps == supervisor.OLD:
        messages.info(request, BUILD_TOO_OLD.format(app=name))
        return
    if caps != supervisor.NEW:
        messages.info(request, BUILD_UNREACHABLE.format(app=name))
        return
    try:
        view = supervisor.get_app(record.app_id)
    except supervisor.SupervisorError:
        messages.info(request, BUILD_UNREACHABLE.format(app=name))
        return
    offer = services.rebuild_offer(record, view)
    if offer is None:
        messages.info(request, BUILD_ASKS_MORE.format(app=name) if _build_widened(record, view)
                      else "Already up to date.")
        return
    # The job's own version, target and the failure already shown before it
    # started: a reply that never came is settled against these only.
    info = {"version": offer["version"], "kind": services.NEW_BUILD, "image": offer["entry"].get("image", ""),
            "failed_before": view.get("rebuild_failed") or {}}
    if not jobs.start(record.app_id, "Updating", _update_build, record.app_id, name, by, info=info):
        messages.info(request, "Something is already running for this app.")
    elif to_list:
        messages.success(request, f"Updating {name}.")


def _build_widened(record, view):
    """Whether the build the supervisor reports asks for more than was approved."""
    if not isinstance(view, dict):
        return False
    if view.get("rebuild_blocked") not in (None, "", "unknown"):
        return True  # the supervisor's own check against what the app was approved for
    if view.get("rebuild_available") is not True:
        return False
    try:
        entry = catalog.find(record.app_id, view.get("installed_version") or record.version)
    except catalog.CatalogError:
        return False
    return bool(view.get("rebuild_available") and services.widened(record, entry))


def _live_version(record):
    """The version the supervisor runs (after a rollback it differs from the
    record's), or None when it can't say."""
    if not supervisor.enabled() or supervisor.capabilities() != supervisor.NEW:
        return None
    try:
        return (supervisor.get_app(record.app_id) or {}).get("installed_version") or None
    except supervisor.SupervisorError:
        return None


@staff_page
@require_POST
def manage_update(request, app_id):
    record = _record(app_id)
    to_list = request.POST.get("next") == "apps"
    back = redirect("hub_settings_apps") if to_list else _back(app_id)
    if request.POST.get("kind") == services.NEW_BUILD:
        _start_build(request, record, to_list)
        return back
    entry = services.update_available(record, version=_live_version(record))
    if entry is None:
        messages.info(request, "Already up to date.")
        return back
    extra = services.widened(record, entry)
    if extra and request.POST.get("approve") != "1":
        return _back(app_id)  # the app page opens with the review card
    new = list(extra.get("permissions", ()))
    permissions = None
    if extra and any(_toggled(p) for p in new):
        # Reads and appliance grants are ticked one by one on the review card; unticked ones are declined.
        ticked = set(request.POST.getlist("perm"))
        off = {p for p in new if _toggled(p) and (p not in ticked or not describe(p).get("grantable", True))}
        new = [p for p in new if p not in off]
        permissions = sorted((set(record.granted_permissions or ()) | set(new)) - off)
    info = {"version": entry["version"], "approved": bool(extra),
            "added": [describe(p)["title"] for p in new]}
    if not jobs.start(app_id, "Updating", _update, app_id, entry["version"], bool(extra), permissions,
                      info=info):
        messages.info(request, "Something is already running for this app.")
    elif to_list:
        messages.success(request, f"Updating {_app_name(record)} to v{entry['version']}.")
    return back


@staff_page
@require_POST
def manage_auto_update(request, app_id):
    record = _record(app_id)
    # Under the app's lease (an update running now would otherwise send the
    # old value after this one); the supervisor is told as a settings sync.
    try:
        services.set_auto_update(app_id, request.POST.get("auto_update") == "on",
                                 by=request.user.get_username())
    except services.Busy:
        # Say what the switch still is; the page shows the stored value (UX rule 12).
        state = "on" if AppInstall.objects.get(app_id=app_id).auto_update else "off"
        # Neutral, like the other "Not updated" notes (nothing went wrong).
        messages.info(request, f"Not changed: {_app_name(record)} is updating. "
                               f"Update automatically is still {state}.", extra_tags="neutral")
    return _back(app_id)


@staff_page
@require_POST
def manage_permissions(request, app_id):
    record = _record(app_id)
    # Limited Home Assistant control isn't on this form (it's the card's).
    services.set_permissions(app_id, [p for p in request.POST.getlist("perm")
                                      if p in (record.requested_permissions or ()) and not _scoped_call(p)],
                             keep_scoped_ha=True)
    messages.success(request, "Permissions saved.")
    return saved_redirect(request, reverse("hub_settings_app_manage", args=[app_id]))


def uninstall_app(app_id, purge, appliances=services.KEEP, expect=services.EXPECT_ANY):
    """Uninstall container app ``app_id``: the one path for Settings → Apps and the home screen's hold menu.

    Everything is checked again under the app's lease, just before anything is
    touched: raises ``services.Busy`` while a job runs for the app here or its
    lease is held anywhere (an install, update or another uninstall), and
    ``services.NotEligible`` if it is no longer an installed container app.
    ``appliances`` and ``expect`` are as for ``services.uninstall``: the Manage
    form sends what it listed; the home screen keeps the appliances.
    """
    if jobs.running(app_id):
        raise services.Busy(app_id, "update")

    def eligible(record):
        if record is None or not record.is_container:
            raise services.NotEligible(f"{app_id} isn't an installed container app")
        if jobs.running(app_id):  # a job started while we took the lease
            raise services.Busy(app_id, "update")

    result = services.uninstall(app_id, purge=purge, appliances=appliances, expect=expect, eligible=eligible)
    jobs.clear(app_id)
    return result


def _names_and(names):
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _appliances_note(app, chosen, outcome, names):
    """The Apps page note for what happened to a connector's appliances (UX spec D, E2): (text, warn)."""
    kept = [names.get(k, k) for k in outcome.get("kept", [])]
    removed = [names.get(k, k) for k in outcome.get("removed", [])]
    pending = [names.get(k, k) for k in outcome.get("still_removing", [])]
    if chosen == services.KEEP:
        if not kept:
            return "", False
        verb = "is" if len(kept) == 1 else "are"
        return f"{app} uninstalled. {_names_and(kept)} {verb} kept with no connector.", False
    if not removed and not pending:
        return "", False
    if not pending:
        verb = "was" if len(removed) == 1 else "were"
        return f"{app} uninstalled. {_names_and(removed)} {verb} removed.", False
    text = f"{app} uninstalled."
    if removed:
        text += f" {_names_and(removed)} {'was' if len(removed) == 1 else 'were'} removed."
    text += (f" {_names_and(pending)} {'is' if len(pending) == 1 else 'are'} still being removed: the history "
             "database didn't answer. The hub keeps trying; you can see it in Settings → Connectors.")
    return text, True


def _uninstall_failed_note(app, exc, names=None):
    """The Manage note when an uninstall failed after its appliances lost their connector (UX spec I):
    (text, link text), amber. ``names`` maps the keys in ``exc.appliances`` to the names the page
    showed. Plain words; the reason from the app manager goes to the log, not the page."""
    names = names or {}
    keys = list(exc.appliances or ())
    n = len(keys)
    who = _names_and([names.get(k) or k for k in keys]) if keys else "Its appliances"
    one = n == 1
    them = "it" if one else "them"
    if exc.waiting:
        return (f"Couldn’t confirm that {app} was uninstalled. {who} {'has' if one else 'have'} no connector "
                f"now. The hub finishes the removal you chose once it knows {app} is gone, or keeps {them} "
                "if it isn’t.", "See Connectors ›")
    return (f"Couldn’t uninstall {app}. {who} {'was' if one else 'were'} kept but {'has' if one else 'have'} "
            "no connector now.", f"Connect {them} ›")


@staff_page
@require_POST
def manage_uninstall(request, app_id):
    from appliances import bindings

    record = _record(app_id)
    as_json = wants_json(request)
    purge = request.POST.get("purge") == "on"
    choice = services.REMOVE if request.POST.get("appliances") == services.REMOVE else services.KEEP
    expect = request.POST.get("appliances_token", "")  # mandatory: a missing one is refused as stale
    app = _app_name(record)
    names = {key: name for _pk, key, name in bindings.uninstall_snapshot(record)[0]} if record is not None else {}
    try:
        result = uninstall_app(app_id, purge=purge, appliances=choice, expect=expect)
    except services.UninstallStale:
        text = (f"Not uninstalled: its appliances changed since you opened this page. {app} is still installed. "
                "Check the list, then uninstall.")
        if as_json:
            return JsonResponse({"ok": False, "error": text, "stale": True, **_uninstall_fields(record)}, status=409)
        messages.info(request, text, extra_tags="neutral slate")
        return _back(app_id)
    except services.HistoryDown:
        text = (f"Not uninstalled: the history database didn't answer. {app} and its appliances are unchanged. "
                "Try again, or choose Keep.")
        if as_json:
            return JsonResponse({"ok": False, "error": text, "info": True}, status=503)
        messages.info(request, text, extra_tags="neutral slate")
        return _back(app_id)
    except services.Busy:
        text = "Wait for the current job to finish first."
        if as_json:
            return JsonResponse({"ok": False, "error": text}, status=409)
        messages.error(request, text)
        return _back(app_id)
    except services.UninstallFailed as exc:
        # Its appliances were settled before the delete: say plainly they aren't monitored now.
        text, link_text = _uninstall_failed_note(app, exc, names)
        link = reverse("appliances_connectors") + "#no-connector"
        log.warning("couldn't uninstall %s: %s", app_id, exc)
        if as_json:
            return JsonResponse({"ok": False, "error": text, "tone": "warn", "link": link, "link_text": link_text},
                                status=502)
        messages.warning(request, format_html('{} <a class="ap-msg-link" href="{}">{}</a>', text, link, link_text))
        return _back(app_id)
    except (services.ServiceError, supervisor.SupervisorError) as exc:
        text = f"Couldn't uninstall: {exc}"
        if as_json:
            return JsonResponse({"ok": False, "error": text}, status=502)
        messages.error(request, text)
        return _back(app_id)
    purged = isinstance(result, dict) and bool(result.get("purged_data"))
    report_pending = isinstance(result, dict) and bool(result.get("report_pending"))
    # Data that stayed is pointed at Leftover data only when that card lists it now.
    leftover = not purged and services.leftover_row(app_id) is not None
    ap_text, ap_warn = _appliances_note(app, choice, (result or {}).get("appliances") or {}, names)
    if purge and purged and report_pending:
        # Its data went, but its connection list is still being cleared: don't say it's all done.
        messages.success(request, REPORT_PENDING)
        if ap_text:
            (messages.warning if ap_warn else messages.success)(request, ap_text)
    elif purge and not purged:
        # Uninstalled, but the data asked to go with it is still on the hub: say so.
        text = f"{app} was uninstalled, but its data couldn\u2019t be deleted, so it\u2019s still on the hub."
        messages.warning(request, format_html("{} You can delete it under {}.", text, _leftover_link())
                         if leftover else text)
        if ap_text:
            (messages.warning if ap_warn else messages.success)(request, ap_text)
    elif ap_text:
        if leftover:
            (messages.warning if ap_warn else messages.success)(
                request, format_html("{} Its data is kept under {}.", ap_text, _leftover_link()))
        else:
            (messages.warning if ap_warn else messages.success)(request, ap_text)
    elif leftover:
        messages.success(request, format_html("Uninstalled. Its data is kept under {}.", _leftover_link()))
    else:
        messages.success(request, "Uninstalled.")
    if as_json:
        return JsonResponse({"ok": True, "purged_data": purged, "report_pending": report_pending,
                             "next": reverse("hub_settings_apps")})
    return redirect("hub_settings_apps")


REPORT_PENDING = "Uninstalled. Its connection list is still being cleared; the hub finishes this by itself."


def _publisher_note(record):
    """UX spec E4: after an update changed the connector's publisher, until its appliances are
    connected again (or removed). ``{text, link}`` or None."""
    from appliances import bindings

    lost = bindings.publisher_lost(record) if record is not None else []
    if not lost:
        return None
    names = _names_and([a.name for a in lost])
    link = (reverse("appliances_connect", args=[lost[0].key]) if len(lost) == 1
            else reverse("appliances_connectors") + "#no-connector")
    return {"text": f"{_app_name(record)} updated. It now comes from a different publisher, so {names} "
                    f"{'has' if len(lost) == 1 else 'have'} no connector until you connect "
                    f"{'it' if len(lost) == 1 else 'them'} again.",
            "link": link, "link_text": "Connect it ›" if len(lost) == 1 else "Connect them ›"}


def _uninstall_fields(record):
    """What the uninstall form lists about a connector's appliances (UX spec D), for the page and for a
    stale reply that reloads the fieldset."""
    from appliances import bindings

    if record is None:
        return {"appliances": [], "appliances_token": "", "reconnects": False}
    # Names and token from one snapshot: the token covers exactly the list shown.
    rows, token = bindings.uninstall_snapshot(record)
    # A reinstall reconnects only bindings that recorded a publisher (the binding's, not the install's:
    # one connected before the hub knew publishers is never reconnected automatically).
    publishers = set(bindings.Binding.objects.filter(install_id=record.pk, until__isnull=True)
                     .values_list("publisher", flat=True))
    return {"appliances": [name for _pk, _key, name in rows], "appliances_token": token,
            "reconnects": bool(publishers) and "" not in publishers}


BULK_UNREACHABLE = "Not updated: the hub can't reach its app manager right now. Your apps are unchanged."


def _update_all(by="", app_ids=()):
    """The Update all worker: only the apps the admin was shown (``app_ids``),
    each checked again; nothing when the app manager can't list its apps."""
    try:
        views = services.bulk_views()
    except services.ViewsUnavailable as exc:
        log.warning("update all skipped: %s", exc)
        return
    services.update_all(views=views, by=by, only=set(app_ids))


def _leftover_link(text="Leftover data"):
    """A link to the Leftover data card, for a message (48 px tall, like any other target)."""
    return format_html('<a class="ap-msg-link" href="{}#leftover-data">{}</a>', reverse("hub_settings_apps"), text)


# What a Leftover data delete says (level, text; {} is the app's name). UX-approved copy.
LEFTOVER_MESSAGES = {
    "deleted": (messages.SUCCESS, "{} data deleted."),
    "already_gone": (messages.SUCCESS, "{} data was already gone."),
    "busy": (messages.WARNING, "{} is being installed or updated, so its data wasn\u2019t deleted. "
                               "Try again when it\u2019s finished."),
    "partial": (messages.WARNING, "Only some of {} data was deleted. The rest is still on the hub. "
                                  "Delete it again to finish."),
    "unknown": (messages.WARNING, "The hub couldn\u2019t confirm whether {} data was deleted. "
                                  "Wait a minute, then {}."),
    "changed": (messages.WARNING, "Nothing was deleted. {} data changed after this page opened. "
                                  "Look at the list again, then delete it if you still want to."),
    "installed": (messages.WARNING, "{} is installed again, so its data is in use. Nothing was deleted."),
    "in_use": (messages.ERROR, "Couldn\u2019t delete {} data, so it\u2019s still on the hub. "
                               "Something on the hub is still using it."),
    "failed": (messages.ERROR, "Couldn\u2019t delete {} data, so it\u2019s still on the hub. "
                               "Try again, or check the hub log."),
    "unreachable": (messages.ERROR, "Couldn\u2019t delete {} data, so it\u2019s still on the hub. "
                                    "The hub couldn\u2019t reach its app manager. Try again in a minute."),
    "unsupported": (messages.ERROR, "Couldn\u2019t delete {} data. This hub can\u2019t do that yet."),
}


@staff_page
@require_POST
def leftover_delete(request, app_id):
    """Settings → Apps → Leftover data: delete what an uninstalled app left, as the page listed it."""
    generation = request.POST.get("generation", "")
    if not services.APP_ID_RE.fullmatch(app_id) or not services.GENERATION_RE.fullmatch(generation):
        return HttpResponseBadRequest("Not an app or not a listed generation.")
    result = services.delete_data(app_id, generation, by=request.user.get_username())
    level, text = LEFTOVER_MESSAGES[result.outcome]
    name = names.app_name(app_id, data=_catalog())
    # Shown with the card (not at the top), so the page comes back to both.
    messages.add_message(request, level, format_html(text, name, _leftover_link("check again"))
                         if result.outcome == "unknown" else text.format(name), extra_tags="leftover")
    return redirect(reverse("hub_settings_apps") + "#leftover-data")


@staff_page
@require_POST
def update_all(request):
    try:
        views = services.bulk_views()
    except services.ViewsUnavailable:
        messages.info(request, BULK_UNREACHABLE)
        return redirect("hub_settings_apps")
    pending = services.pending_updates(views=views)
    pending = [(r, e, k) for r, e, k in pending if not jobs.running(r.app_id)]
    ready = [r for r, e, _kind in pending if not services.widened(r, e)]
    held = [_app_name(r) for r, e, _kind in pending if services.widened(r, e)]
    wait = f" {', '.join(held)} {'needs' if len(held) == 1 else 'need'} your approval first." if held else ""
    if not ready:
        messages.info(request, "Nothing to update without your approval." + wait)
    elif not jobs.start("*", "Updating all", _update_all, request.user.get_username(),
                        [r.app_id for r in ready]):
        messages.info(request, "An update is already running.")
    else:
        n = len(ready)
        messages.success(request, f"Updating {n} app{'s' if n != 1 else ''} in the background.{wait}")
    return redirect("hub_settings_apps")
