"""Settings → Phone notifications: where apps' ``notify.phone`` messages go.

The ntfy topic is write-only, like the Azure Speech key: the page only says
whether one is saved. See :mod:`hub_settings.phone`.
"""
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from . import phone, vault
from .models import AppSetting
from .views import _render, saved_redirect, staff_page

TEST_RESULTS = {"ok", "fail", "none"}


def _save(key, value, user):
    if value is None:
        AppSetting.objects.filter(app_id="hub", key=key).delete()
    else:
        AppSetting.objects.update_or_create(app_id="hub", key=key, defaults={"value": value, "updated_by": user})


def _page(request, errors=None, posted=None, status=200):
    posted = posted or {}
    tested = request.GET.get("tested", "")
    return _render(
        request, "hub_settings/phone.html", "phone",
        server=posted.get("server", phone.server()), default_server=phone.DEFAULT_SERVER,
        link_base=posted.get("link_base", phone.link_base()),
        topic_set=phone.topic_saved(), vault_ok=vault.available(),
        tested=tested if tested in TEST_RESULTS else "", hub_name=phone.hub_name(),
        rate_limit=phone.RATE_LIMIT, dedupe_hours=phone.DEDUPE_SECONDS // 3600,
        errors=errors or {}, has_errors=bool(errors), just_saved=request.GET.get("saved") == "1",
        status=status,
    )


@staff_page
@sensitive_post_parameters()
@sensitive_variables("topic")
def phone_settings(request):
    if request.method != "POST":
        return _page(request)
    post = request.POST
    if post.get("clear_topic"):
        vault.delete_secret(phone.VAULT_OWNER, phone.TOPIC_KEY)
        return saved_redirect(request, f"{request.path}?saved=1")

    errors = {}
    server = post.get("server", "").strip().rstrip("/")
    if server and not phone.SERVER_RE.match(server):
        errors["server"] = "Like https://ntfy.sh or https://ntfy.example.com."
    link_base = post.get("link_base", "").strip().rstrip("/")
    if link_base and not phone.LINK_BASE_RE.match(link_base):
        errors["link_base"] = "Like https://hub.example.com, with no path."
    topic = post.get("topic", "").strip()
    if topic:
        if not vault.available():
            errors["topic"] = "The secret store has no key on this hub; see the README."
        elif not phone.TOPIC_RE.match(topic):
            errors["topic"] = "Letters, digits, - and _ only, up to 64."
    if errors:
        return _page(request, errors, {"server": server, "link_base": link_base}, status=400)

    _save(phone.SERVER_KEY, None if not server or server == phone.DEFAULT_SERVER else server, request.user)
    _save(phone.LINK_BASE_KEY, link_base or None, request.user)
    if topic:
        vault.set_secret(phone.VAULT_OWNER, phone.TOPIC_KEY, topic, user=request.user)
        phone.reset()
    return saved_redirect(request, f"{request.path}?saved=1")


@staff_page
@require_POST
def phone_test(request):
    """Send a test notification with the saved settings, then back to the page."""
    if not phone.topic_saved():
        result = "none"
    else:
        ok, _message = phone.send_test()
        result = "ok" if ok else "fail"
    return redirect(f"{reverse('hub_settings_phone')}?tested={result}")
