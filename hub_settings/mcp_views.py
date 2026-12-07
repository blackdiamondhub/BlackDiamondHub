"""Settings → MCP access: the enable switch, tokens, the log-apps allowlist and Activity.

Staff can look; only superusers change anything. A token is shown once, on the
page answering its creation (``Cache-Control: no-store``), and never stored.
"""
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponseForbidden
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from hub_mcp import config, tokens
from hub_mcp.models import McpAuditEntry, McpClient

from .views import _render, saved_redirect, staff_page

ACTIVITY_PAGE = 50
NONCE_RE = re.compile(r"[\w-]{16,32}")


def _clients():
    since = timezone.now() - timedelta(hours=24)
    rows = McpClient.objects.annotate(calls_24h=Count("audit", filter=Q(audit__created__gte=since)))
    return list(rows.order_by("revoked_at", "-created"))


def _log_app_choices():
    from broker.models import AppInstall

    chosen = set(config.log_apps())
    installed = set(AppInstall.objects.filter(runtime=AppInstall.CONTAINER).values_list("app_id", flat=True))
    return [{"id": a, "checked": a in chosen, "installed": a in installed} for a in sorted(installed | chosen)]


def _page(request, status=200, **extra):
    context = {
        "enabled": config.enabled(),
        "listener": config.listener_running(),
        "last_beat": config.last_beat(),
        "mcp_port": settings.MCP_PORT,
        "clients": _clients(),
        "log_apps": _log_app_choices(),
        "presets": [(key, label, scopes) for key, (label, scopes) in tokens.PRESETS.items()],
        "scopes": [(s, tokens.SCOPE_LABELS[s]) for s in tokens.SCOPES],
        "expiry_days": tokens.EXPIRY_DAYS,
        "default_days": tokens.DEFAULT_EXPIRY_DAYS,
        "can_edit": request.user.is_superuser,
        "just_saved": request.GET.get("saved") == "1",
        "status": status,
        "create_nonce": secrets.token_urlsafe(16),
    }
    context.update(extra)
    resp = _render(request, "hub_settings/mcp.html", "mcp", **context)
    if "token" in extra or "already" in extra:
        resp["Cache-Control"] = "no-store"
    return resp


def _scopes_from(post):
    preset = post.get("preset", "read")
    if preset in tokens.PRESETS:
        return preset, list(tokens.PRESETS[preset][1])
    return "custom", [s for s in tokens.SCOPES if post.get(f"scope_{s}")]


@sensitive_variables("token")
def _create(request):
    # Each rendering of the form carries a fresh nonce; a resubmit (reload, back,
    # double-click) of one that already minted a token mints nothing.
    nonce = request.POST.get("nonce", "")
    if McpClient.objects.filter(create_nonce=nonce).exists():
        return _page(request, already=True)
    name = (request.POST.get("token_name") or "").strip()
    preset, scopes = _scopes_from(request.POST)
    errors = {}
    if not NONCE_RE.fullmatch(nonce):
        errors["form"] = "The form was out of date. Try again."
    if not name:
        errors["name"] = "Give it a name, like “Stefan laptop — bdh-read”."
    elif len(name) > 60:
        errors["name"] = "At most 60 characters."
    if not scopes:
        errors["scopes"] = "Pick at least one scope."
    try:
        days = int(request.POST.get("days", tokens.DEFAULT_EXPIRY_DAYS))
    except ValueError:
        days = 0
    if days not in tokens.EXPIRY_DAYS:
        errors["days"] = "Pick an expiry."
    if set(scopes) & tokens.WRITE_SCOPES and not request.user.check_password(request.POST.get("password", "")):
        errors["password"] = "Enter your password to create a token that can change things."
    form = {"name": name, "preset": preset, "scopes": scopes, "days": days}
    if errors:
        return _page(request, status=400, form=form, errors=errors)
    try:
        with transaction.atomic():
            client, token = tokens.mint(name, scopes, days=days, user=request.user, nonce=nonce)
    except IntegrityError:
        if McpClient.objects.filter(create_nonce=nonce).exists():
            return _page(request, already=True)
        raise
    mixed = tokens.LOGS_READ in scopes and bool(set(scopes) & tokens.WRITE_SCOPES)
    return _page(request, created=client, token=token, mixed=mixed)


@staff_page
@sensitive_post_parameters("password")
def mcp(request):
    if request.method != "POST":
        return _page(request)
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only a superuser can change MCP access.")
    action = request.POST.get("op")
    if action == "create":
        return _create(request)
    if action == "revoke":
        client = McpClient.objects.filter(public_id=request.POST.get("client", "")).first()
        if client is not None and client.revoked_at is None:
            client.revoked_at = timezone.now()
            client.save(update_fields=["revoked_at"])
        return saved_redirect(request, reverse("hub_settings_mcp") + "?saved=1")
    if action == "settings":
        config.set_enabled(request.POST.get("enabled") == "on", request.user)
        config.set_log_apps(request.POST.getlist("log_apps"), request.user)
        return saved_redirect(request, reverse("hub_settings_mcp") + "?saved=1")
    return _page(request, status=400)


@staff_page
def mcp_activity(request):
    qs = McpAuditEntry.objects.select_related("client").order_by("-id")
    try:
        before = int(request.GET.get("before", ""))
    except ValueError:
        before = None
    if before:
        qs = qs.filter(id__lt=before)
    rows = list(qs[:ACTIVITY_PAGE + 1])
    more = len(rows) > ACTIVITY_PAGE
    rows = rows[:ACTIVITY_PAGE]
    return _render(request, "hub_settings/mcp_activity.html", "mcp", rows=rows,
                   next_before=rows[-1].id if more and rows else None)
