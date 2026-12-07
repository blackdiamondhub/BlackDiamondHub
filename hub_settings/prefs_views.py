"""Settings → Preferences: the household's standing preferences (``hub_settings.prefs``).

The on/off switch (default off), the entries (add, edit, delete, delete all),
who added each and when, and the apps that can read them. Admins only.
"""
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from . import prefs
from .views import _render, staff_page

NOTICES = {"on": "Preferences are on.", "off": "Preferences are off.", "added": "Saved.",
           "edited": "Saved.", "deleted": "Removed.", "cleared": "Every preference was deleted."}


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _page(request, error="", posted=None, editing=None, status=200):
    rows = [{"pref": p, "who": prefs.describe_source(p.source), "kind_label": prefs.KIND_LABELS.get(p.kind, p.kind)}
            for p in prefs.entries()]
    done = request.GET.get("done", "")
    return _render(
        request, "hub_settings/preferences.html", "prefs",
        enabled=prefs.enabled(), rows=rows, kinds=list(prefs.KIND_LABELS.items()),
        max_text=prefs.MAX_TEXT, max_entries=prefs.MAX_ENTRIES, full=len(rows) >= prefs.MAX_ENTRIES,
        apps=prefs.apps_with_grant(), error=error, posted=posted or {},
        editing=editing if editing is not None else _int(request.GET.get("edit")),
        notice=NOTICES.get(done, ""), status=status)


def _done(what):
    return redirect(f"{reverse('hub_settings_prefs')}?done={what}")


@staff_page
@require_http_methods(["GET", "POST"])
def preferences(request):
    if request.method != "POST":
        return _page(request)
    post = request.POST
    action = post.get("op", "")
    user = request.user
    try:
        if action == "enable" and post.get("enabled") in ("true", "false"):
            on = post["enabled"] == "true"
            prefs.set_enabled(on, user)
            return _done("on" if on else "off")
        if action == "add":
            prefs.add(post.get("text", ""), post.get("kind", ""), f"settings:{user.get_username()}")
            return _done("added")
        if action == "edit":
            prefs.edit(_int(post.get("pref")), post.get("text", ""), post.get("kind", ""))
            return _done("edited")
        if action == "delete":
            prefs.forget(_int(post.get("pref")))
            return _done("deleted")
        if action == "delete_all" and post.get("confirm") == "yes":
            prefs.delete_all()
            return _done("cleared")
    except prefs.Invalid as exc:
        editing = _int(post.get("pref")) if action == "edit" else None
        return _page(request, str(exc), {"action": action, "text": post.get("text", "")[:500],
                                         "kind": post.get("kind", "")}, editing, status=400)
    return _page(request, "That didn't work; try again.", status=400)
