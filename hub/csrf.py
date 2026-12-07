"""CSRF failures: a page's own fetch gets JSON it can read, a browser gets Django's page.

The CSRF token lives in the session (CSRF_USE_SESSIONS), so when a session ends while a page
is open, the page's next post fails the CSRF check before any view runs: no sign-in redirect,
just a 403. A hold reading that with hubReply (hub/static/hub/reply.js) has to tell "signed
out, sign in again" from "the hub said no", so a fetch gets {"ok": false, "signed_in": ...}.
A plain form post (Accept: text/html) still gets Django's own page.
"""
from django.http import JsonResponse
from django.views.csrf import csrf_failure as django_csrf_failure


def csrf_failure(request, reason=""):
    if "text/html" in request.headers.get("Accept", ""):
        return django_csrf_failure(request, reason=reason)
    user = getattr(request, "user", None)
    return JsonResponse({"ok": False, "error": "csrf",
                         "signed_in": bool(user and user.is_authenticated)}, status=403)
