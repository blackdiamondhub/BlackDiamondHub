"""Manage's Home Assistant card (Save) and the Choose page (UX spec rev 2 §2, §4)."""
import logging

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from broker import ha_policy, names, services
from broker.models import AppInstall

from . import ha_access
from .views import _render, saved_redirect, staff_page

log = logging.getLogger(__name__)


def _record(app_id):
    record = AppInstall.objects.filter(app_id=app_id, runtime=AppInstall.CONTAINER).first()
    if record is None:
        raise Http404("no such app")
    return record


def _manage(app_id, anchor="ha"):
    return reverse("hub_settings_app_manage", args=[app_id]) + f"#{anchor}"


SCENE_CHANGED = "This scene changed. Check its list again."
# Choose, after a Save Home Assistant didn't answer (UX §6.1): the page's one
# amber note; the ticks show the saved list, not the picks that weren't saved.
HA_UNSAVED = "Home Assistant isn't answering, so nothing was saved. You can change this list when it's back."
HA_DOWN = "Home Assistant isn't answering, so this list can't be changed now. What's saved is unchanged."
_UNSAVED_KEY = "ha_choose_unsaved"


def selection(card, posted_lines, posted_scenes, posted_keep=()):
    """``(permissions, picks, reapprove)`` for save_ha_access from the card
    as shown and what the form posted: the fixed lines ticked, every chosen
    line (the list is the control), and the scenes left on. A grouped line
    the admin didn't touch (``keep``: posted only while it still shows as
    it was) keeps exactly the strings it holds, so a line showing some of
    its strings (mixed) never saves more than it showed; ticking one grants
    all of it, unticking revokes all. A scene Home Assistant can't describe
    now keeps its state as it was. A changed scene left on is approved again."""
    desc = card["desc"]
    lines, scenes, keep = set(posted_lines), set(posted_scenes), set(posted_keep)
    perms, picks, reapprove = [], {}, []
    for ln in desc["lines"] + desc["after"]:
        if ln["kind"] == "chosen":
            perms += ln["perms"]
        elif ln["id"] in keep:
            perms += ln["granted"]
        elif ln["id"] in lines:
            perms += ln["perms"]
    for block in desc["scenes"]:
        on_approve = []
        for r in block["rows"]:
            if r["unknown"]:
                on = r["on"] and (r["approved"] or bool(r["perm"]))  # as it was: nothing to check it against
            else:
                on = r["key"] in scenes
            if r["perm"]:
                if on:
                    perms.append(r["perm"])
            elif on:
                on_approve.append(r["id"])
            if on and not r["unknown"] and r["changed"] is not None:
                reapprove.append(r["key"])
        if block["approve_perms"]:
            perms += block["approve_perms"]
            picks[(block["instance"], "approve:scene")] = on_approve
    return sorted(set(perms)), picks, reapprove


def stale_scenes(card, posted_scenes, seen):
    """The scenes left on whose reach now isn't what the form showed (or
    that the form didn't show): Save refuses them all (SCENE_CHANGED)."""
    on = set(posted_scenes)
    out = []
    for block in card["desc"]["scenes"]:
        for r in block["rows"]:
            if r["key"] in on and not r["unknown"]:
                if seen.get(tuple(r["key"].split("|", 1))) != r["hash"]:
                    out.append(r["key"])
    return out


@staff_page
@require_POST
def save_access(request, app_id):
    record = _record(app_id)
    name = names.install_name(record)
    card = ha_access.card(record)
    if card is None or card["state"] not in ("limited", "waiting"):
        return redirect(_manage(app_id))
    posted_scenes = request.POST.getlist("scene")
    seen = ha_policy.scene_seen(request.POST.getlist("scene_hash"))
    if stale_scenes(card, posted_scenes, seen):
        # Manage shows the scene's members as they are now; nothing was saved.
        messages.warning(request, SCENE_CHANGED)
        return redirect(_manage(app_id))
    perms, picks, reapprove = selection(card, request.POST.getlist("line"), posted_scenes,
                                        request.POST.getlist("keep"))
    try:
        services.save_ha_access(app_id, permissions=perms, picks=picks, reapprove=reapprove,
                                by=request.user.get_username(), seen=seen)
    except ha_policy.SceneChanged:
        messages.warning(request, SCENE_CHANGED)
        return redirect(_manage(app_id))
    except (services.AccessChangePending, services.Busy):
        messages.info(request, f"Not saved: {name} is being updated. What it can control is unchanged. "
                               "Try again in a minute.", extra_tags="neutral")
        return redirect(_manage(app_id))
    except Exception:
        log.exception("saving %s's Home Assistant access", app_id)
        messages.error(request, f"Not saved. What {name} can control is unchanged.")
        return redirect(_manage(app_id))
    if card["state"] == "waiting":
        messages.success(request, f"Saved. {name} can now control only what's listed.")
    else:
        messages.success(request, "Saved.")
    return saved_redirect(request, _manage(app_id))


def _parse_kind(record, kind):
    found = ha_access.choose_line(record, kind)
    if found is None:
        raise Http404("no such list")
    return found


@staff_page
def choose(request, app_id, kind):
    record = _record(app_id)
    inst, cap, grants = _parse_kind(record, kind)
    name = names.install_name(record)
    if request.method == "POST":
        nm = ha_access.names_for(inst)
    else:
        # Save is offered only if the list this page shows was read from Home
        # Assistant now (the same source: get_services for phones, states and
        # the registry for things). A cached flag never enables Save; the
        # cache only supplies names when the fresh read failed.
        fresh = ha_access.fresh_names(inst)
        live = fresh.ok_for(cap[5:])
        nm = fresh if live else (ha_access.cached_names(inst) or fresh)
    things = nm.matching(cap[5:])
    domain = cap[5:].split(".", 1)[0]
    plural = ha_access.noun(domain, things)
    services_ = {ha_access._grant(p).service for p in grants}
    phrase = ha_access.phrase(domain, services_)
    if request.method == "POST":
        # Checked against Home Assistant now, not a cached list from before an outage.
        items = ha_access.choose_items(record, inst, cap,
                                       names_of=lambda i: ha_access.names_for(i, fresh=True))
        if not items["names_ok"]:
            # The list can't be checked against Home Assistant: every pick stays as it was.
            request.session[_UNSAVED_KEY] = request.path
            return redirect(request.path)
        chosen = [t for t in request.POST.getlist("pick") if t in items["valid"]]
        before = sum(1 for g in items["groups"] for r in g["rows"] if r["on"])
        had = (f"{name} still has the {before} {plural if before != 1 else ha_access.noun(domain, things, one=True)}"
               " it had." if before else f"{name} still can't use any {plural}.")
        try:
            after = services.save_ha_picks(app_id, inst, cap, chosen, by=request.user.get_username())
        except (services.AccessChangePending, services.Busy):
            messages.info(request, f"Not saved: {name} is being updated. {had} Try again in a minute.",
                          extra_tags="neutral")
            return redirect(request.path)
        except (services.ServiceError, ValueError):
            messages.error(request, f"Not saved. {had}")
            return redirect(request.path)
        except Exception:
            log.exception("saving %s's %s list", app_id, cap)
            messages.warning(request, "It may not have saved. Reload the page to check.")
            return redirect(request.path)
        n = len(after)
        what = plural if n != 1 else ha_access.noun(domain, things, one=True)
        messages.success(request, f"Saved. {name} can use {n} {what}." if n else f"Saved. {name} can't use any {plural}.")
        return saved_redirect(request, request.path)
    items = ha_access.choose_items(record, inst, cap, names_of=lambda i: nm, live=live)
    unsaved = request.session.pop(_UNSAVED_KEY, None) == request.path
    if unsaved or not items["names_ok"]:
        # Nothing can be saved now: the saved list shows, read-only (one note).
        items = {**items, "names_ok": False}
    meta_icon = names.install_icon(record)
    mark = request.GET.get("mark") or ""
    return _render(request, "hub_settings/ha_choose.html", "apps", app_id=app_id, name=name, icon=meta_icon,
                   title=f"Choose {plural}", plural=plural,
                   sub=f"{name} can {phrase[4:]} the {plural} you choose." if phrase.startswith("Can ")
                   else f"{name} can use the {plural} you choose.",
                   items=items, q=request.GET.get("q") or "", mark=mark,
                   ha_note=HA_UNSAVED if unsaved else HA_DOWN,
                   # Only when the page shows a time ("Last used ..."); otherwise it's noise.
                   tz_note=ha_access.tz_note() if any(r.get("last") for g in items["groups"]
                                                      for r in g["rows"]) else "",
                   where=ha_access._instance_label(inst), heat_word=_heat_word(domain),
                   start_all=not items["chosen"],
                   manage_url=reverse("hub_settings_app_manage", args=[app_id]))


def _heat_word(domain):
    return "heating" if domain in ("switch", "climate", "water_heater", "number") else ""
