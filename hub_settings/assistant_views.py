"""Settings → Voice assistant: the on/off switch, who changed it and when.

The same switch as the home page's title bar (``hub_settings.assistant_switch``).
Also whether purchases and other ``touch`` tools need a tap on the screen
(``hub.tools.touch_confirm``).
"""
from django.http import Http404
from django.shortcuts import redirect
from django.views.decorators.http import require_http_methods

from . import assistant_switch
from .models import AppSetting
from .views import _render, staff_page

SOURCES = {"screen": "Home screen", "admin": "Admin", "mcp": "Admin (assistant tools)"}


def describe(row):
    """Who changed it, for the history list."""
    if row.source.startswith("app:"):
        who = f"App: {row.source[4:]}"
    else:
        who = SOURCES.get(row.source, row.source)
    return f"{who} ({row.actor})" if row.actor else who


@staff_page
@require_http_methods(["GET", "POST"])
def assistant(request):
    if not assistant_switch.installed():
        raise Http404("no voice assistant installed")
    if request.method == "POST":
        on = request.POST.get("enabled")
        if on in ("true", "false"):
            assistant_switch.set_enabled(on == "true", "admin", request.user.get_username(), "Settings")
        touch = request.POST.get("touch")
        if touch in ("true", "false"):
            from hub.tools import TOUCH_CONFIRM

            AppSetting.objects.update_or_create(
                app_id="hub", key=TOUCH_CONFIRM, defaults={"value": touch == "true", "updated_by": request.user})
        return redirect("hub_settings_assistant")
    from hub.tools import touch_confirm

    rows = [{"row": r, "who": describe(r)} for r in assistant_switch.history()]
    return _render(request, "hub_settings/assistant.html", "assistant",
                   state=assistant_switch.state(), last=rows[0] if rows else None, rows=rows,
                   touch=touch_confirm(), wake=assistant_switch.wake_phrase())
