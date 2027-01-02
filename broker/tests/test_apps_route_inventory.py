"""Every route that can answer under ``/apps/`` is known and gated (#470).

The class of bug in #470 was a route under ``/apps/`` that skipped the guest
gate. This walks the **effective** root resolver (``ROOT_URLCONF``) through
every include, ``path`` and ``re_path``, and collects each route that could
match a path under ``/apps/``: a route is left out only when its required
literal prefix provably differs from ``apps/`` (every level anchored, no
alternation, see ``required_prefix``). The set must equal the table
below exactly, by (full pattern, ``module.qualname`` of the callback): a new
route anywhere, inside or outside ``broker.urls``, fails until it is classified
and its gate is tested here. Test ids are the plan's on issue #470.
"""
import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.http import HttpResponse
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, include, path, re_path, resolve
from django.utils import timezone

from broker import lifecycle, remote, supervisor
from broker.tests.test_share_blob_access import BlobTestCase, set_shared

APP = "app_gated"
BLOB = "blob_gated"
NAV = "nav_redirect"

INVENTORY = {
    ("apps/_nav/", "broker.views.navigate"): NAV,
    ("apps/_share/<str:sha>", "broker.views.share_blob"): BLOB,
    ("apps/<slug:app_id>/_bare/", "broker.views.bare"): APP,
    ("apps/<slug:app_id>/_bare/<path:path>", "broker.views.bare"): APP,
    ("apps/<slug:app_id>/_raw/<path:path>", "broker.views.raw"): APP,
    ("apps/<slug:app_id>/_access", "broker.views.access"): APP,
    ("apps/<slug:app_id>/", "broker.views.shell"): APP,
    ("apps/<slug:app_id>/<path:path>", "broker.views.shell"): APP,
}

# A guest request for hidden app "cams" on each app-gated route.
APP_PROBES = {
    ("apps/<slug:app_id>/_bare/", "broker.views.bare"): "/apps/cams/_bare/",
    ("apps/<slug:app_id>/_bare/<path:path>", "broker.views.bare"): "/apps/cams/_bare/live",
    ("apps/<slug:app_id>/_raw/<path:path>", "broker.views.raw"): "/apps/cams/_raw/snap/front.jpg",
    ("apps/<slug:app_id>/_access", "broker.views.access"): "/apps/cams/_access",
    ("apps/<slug:app_id>/", "broker.views.shell"): "/apps/cams/",
    ("apps/<slug:app_id>/<path:path>", "broker.views.shell"): "/apps/cams/live",
}

TARGET = "apps/"


def _scan(regex):
    """``(literal text, how the scan ended)`` for one resolver level's regex
    with its anchor removed: ``"end"`` at ``$``/``\\Z`` (the literal is the rest
    of the path), ``"all"`` when the whole level is literal, else ``"stop"``
    at the first character that isn't a plain literal."""
    out, i = [], 0
    while i < len(regex):
        c = regex[i]
        if c == "\\" and i + 1 < len(regex):
            n = regex[i + 1]
            if n in "Zz" and i + 2 == len(regex):
                return "".join(out), "end"
            if n.isalnum():                 # \d, \w, \b, \A ...: not literal
                return "".join(out), "stop"
            out.append(n)
            i += 2
            continue
        if c == "$" and i + 1 == len(regex):
            return "".join(out), "end"
        if c in "*+?{":
            if out:
                out.pop()                   # the quantifier makes the last char optional
            return "".join(out), "stop"
        if c in "()[].|^$\\":
            return "".join(out), "stop"
        out.append(c)
        i += 1
    return "".join(out), "all"


def _alternates(regex):
    """Whether ``regex`` has a ``|`` that isn't escaped or in a ``[...]`` class.
    Any such ``|``, at the top level or in a group, voids the level's prefix:
    a later branch may match where the first can't."""
    i, in_class = 0, False
    while i < len(regex):
        c = regex[i]
        if c == "\\":
            i += 2
            continue
        if in_class:
            in_class = c != "]"
        elif c == "[":
            in_class = True
            i += 2 if regex[i + 1:i + 2] == "]" else 1    # a leading ] is literal
            if regex[i:i + 1] == "^":
                i += 1
                if regex[i:i + 1] == "]":
                    i += 1
            continue
        elif c == "|":
            return True
        i += 1
    return False


def required_prefix(levels):
    """``(literal every matched path starts with, whether it is the whole path)``
    for a route given as its resolver levels' regexes, outermost first.

    Django matches each level with ``regex.search`` on what the levels above
    left, so a level only adds to the prefix if it is anchored (``^`` or
    ``\\A``) and has no alternation; the first that isn't ends the prefix."""
    out = ""
    for k, regex in enumerate(levels):
        anchor = 1 if regex.startswith("^") else 2 if regex.startswith("\\A") else 0
        if not anchor or _alternates(regex):
            return out, False
        literal, how = _scan(regex[anchor:])
        out += literal
        if how == "end":
            return out, k == len(levels) - 1
        if how == "stop":
            return out, False
    return out, False


def may_match_apps(levels):
    """False only when no path under ``/apps/`` can reach the route: its
    required prefix provably differs from ``apps/``."""
    if isinstance(levels, str):
        levels = [levels]
    literal, whole = required_prefix(levels)
    if whole:
        return literal.startswith(TARGET)
    return literal.startswith(TARGET) or TARGET.startswith(literal)


def callback_id(callback):
    view = getattr(callback, "view_class", None) or getattr(callback, "cls", None) or callback
    return f"{view.__module__}.{view.__qualname__}"


def walk(resolver=None, route="", levels=()):
    """``[(full route, per-level regexes, callback id)]`` for every endpoint."""
    resolver = resolver or get_resolver()
    out = []
    for entry in resolver.url_patterns:
        part_route = str(entry.pattern)
        part_levels = levels + (entry.pattern.regex.pattern,)
        if isinstance(entry, URLResolver):
            out += walk(entry, route + part_route, part_levels)
        elif isinstance(entry, URLPattern):
            out.append((route + part_route, part_levels, callback_id(entry.callback)))
    return out


def apps_routes(resolver=None):
    return {(full, cb) for full, levels, cb in walk(resolver) if may_match_apps(levels)}


def check_inventory(test, resolver=None):
    found = apps_routes(resolver)
    test.assertEqual(sorted(found - set(INVENTORY)), [], "unclassified routes under /apps/")
    test.assertEqual(sorted(set(INVENTORY) - found), [], "classified routes that no longer exist")


class PrefixTests(SimpleTestCase):
    def test_may_match_apps(self):
        for levels, expect in (
                ("^apps/_share/(?P<sha>[^/]+)\\Z", True), ("^media/(?P<path>.*)$", False),
                ("^(?P<x>.*)$", True), ("^\\Z", False), ("^", True), ("^ap+s/", True), ("^a(?:pp)s/", True),
                ("^hub/api/", False), ("^og\\-image\\.png\\Z", False), ("^apps\\Z", False),
                ("^(?i)apps/", True), ("\\Aapps/x", True), ("\\Amedia/x", False),
                # alternation: a later branch may match
                ("^media/|^apps/(?P<x>.*)$", True), ("^media/(?P<x>.*)|apps/", True),
                ("^(?:media|apps)/(?P<x>.*)$", True), ("^media/(?:a|b)", True),
                ("^media/[|]x", False), ("^media/\\|apps", False), ("^media/[]|]x", False),
                # unanchored: Django searches, so it matches anywhere
                ("apps/(?P<x>.*)/_u$", True), ("media/(?P<x>.*)$", True), ("x?apps/", True), ("pps/", True),
                # several levels
                (["^media/", "apps/(?P<x>.*)"], False), (["^", "apps/x"], True), (["^", "^apps/x"], True),
                (["^ap", "^ps/x"], True), (["^x/", "^(?:y|apps)"], False), (["^", "^media/"], False),
                (["^", "^(?P<a>[^/]+)/", "^z\\Z"], True), (["^media$", "^apps/"], False)):
            with self.subTest(levels):
                self.assertEqual(may_match_apps(levels), expect)


class T13InventoryTests(TestCase):
    def test_t13_every_apps_route_is_classified(self):
        check_inventory(self)
        self.assertEqual(sorted(APP_PROBES), sorted(k for k, v in INVENTORY.items() if v == APP))

    def test_t13_callbacks_resolve_to_the_classified_views(self):
        from django.urls import resolve

        for (route, cb), probe in APP_PROBES.items():
            with self.subTest(route):
                self.assertEqual(callback_id(resolve(probe).func), cb)
                self.assertEqual(resolve(probe).route, route)


@override_settings(ALLOWED_HOSTS=["hub.local", "testserver"])
class T13GateTests(BlobTestCase):
    """Each classified route, for each principal and share state."""

    WAKERS = [(lifecycle, "ensure_running"), (lifecycle, "touch"), (remote, "_wake"), (remote, "_ready"),
              (remote, "call_hook"), (remote, "fetch_manifest"), (supervisor, "start"), (supervisor, "astart"),
              (supervisor, "activity")]

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def wake_mocks(self, fail=True):
        mocks = []
        for owner, name in self.WAKERS:
            kw = {"side_effect": AssertionError(f"{name} called")} if fail else {"return_value": True}
            patcher = mock.patch.object(owner, name, **kw)
            mocks.append((name, patcher.start()))
            self.addCleanup(patcher.stop)
        return mocks

    def raw_reply(self):
        body = b"\x89PNG"
        resp = mock.Mock(status_code=200, content=body,
                         headers={"Content-Type": "image/png", "Content-Length": str(len(body)),
                                  "Cache-Control": "public, max-age=31536000, immutable"})
        resp.iter_content.return_value = iter([body])
        return resp

    def test_t13_hidden_app_is_404_no_store_for_a_guest_without_waking(self):
        mocks = self.wake_mocks()
        for key, probe in APP_PROBES.items():
            with self.subTest(key[0]):
                resp = self.client.get(probe)
                self.assertEqual(resp.status_code, 404)
                self.assertEqual(resp["Cache-Control"], "private, no-store")
        resp = self.client.get(f"/apps/_share/{self.sha}")
        self.assertEqual((resp.status_code, resp["Cache-Control"]), (404, "private, no-store"))
        for name, m in mocks:
            self.assertFalse(m.called, name)

    def test_t13_nav_only_redirects_to_permitted_pages(self):
        """``_nav`` serves nothing itself: a 302 to one of the hub pages an app
        may name (NAV_NAMES), or a 404. Never to the broker's own ``_`` pages."""
        from django.urls import reverse

        from broker.views import NAV_NAMES

        self.assertEqual(NAV_NAMES, {"landing_page", "broker:shell", "broker:shell_path", "hub_settings_app",
                                     "netroutes_settings"})
        permitted = {("landing_page", ()): "/", ("broker:shell", ("cams",)): "/apps/cams/",
                     ("broker:shell_path", ("cams", "x/y")): "/apps/cams/x/y",
                     ("hub_settings_app", ("cams",)): reverse("hub_settings_app", args=["cams"]),
                     ("netroutes_settings", ()): reverse("netroutes_settings")}
        for (name, args), location in permitted.items():
            with self.subTest(name):
                resp = self.client.get("/apps/_nav/", {"name": name, "args": json.dumps(list(args))})
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp["Location"], location)
                self.assertIn(resp["Location"], set(permitted.values()))
        for name, args in (("admin:index", []), ("broker:raw", ["cams", "x"]), ("broker:shell", ["_raw"]),
                           ("broker:shell", ["_share"]), ("broker:shell_path", ["cams", "/_x"]),
                           ("broker:shell_path", ["_share", "0" * 64]), ("broker:share_blob", ["0" * 64]),
                           ("broker:navigate", []), ("landing_page", "notalist"), ("landing_page", [{"a": 1}])):
            with self.subTest(denied=name, args=args):
                resp = self.client.get("/apps/_nav/", {"name": name, "args": json.dumps(args)})
                self.assertEqual(resp.status_code, 404)
                self.assertFalse(resp.has_header("Location"))
    def test_t13_cache_invariant_over_principals_and_share_state(self):
        """No response under /apps/ is ever ``public``; every 404 is ``private,
        no-store``; a blob 200 is ``private`` and revalidated or not stored. The
        app's own (private) caching, ``immutable`` included, is kept only for an
        admin on an app guests can use too (#469 R-3, ``caching_allowed``), and
        only on the app's own routes, never on ``_share``."""
        from hub.tests import test_hub
        from hub.tests.test_hub import STAY_PLUGINS

        self.wake_mocks(fail=False)
        User.objects.create_user("plain", password="x")
        User.objects.create_user("stefan", password="x", is_staff=True)
        User.objects.create_user("household", is_staff=True)
        self.grant(consumer="cams")
        probes = list(APP_PROBES.values()) + [f"/apps/_share/{self.sha}", "/apps/_nav/?name=landing_page"]

        def principals():
            yield "anonymous", None
            yield "non-staff", "plain"
            yield "admin", "stefan"

        for shared in ((), ("cams",)):
            set_shared(*shared)
            for label, username in principals():
                self.client.logout()
                if username:
                    self.client.login(username=username, password="x")
                self._sweep(f"{label} shared={shared}", probes, keep=bool(shared) and label == "admin")
            # An anonymous request during an admin stay: still a guest.
            self.client.logout()
            self.addCleanup(test_hub.HOOK_STATE.clear)
            test_hub.HOOK_STATE["stay"] = test_hub.Stay("Household", checkout=timezone.now() + timedelta(days=2),
                                                        admin=True)
            with self.settings(HUB_PLUGINS=STAY_PLUGINS):
                self._sweep(f"admin stay shared={shared}", probes, keep=False)
            test_hub.HOOK_STATE.clear()

    def _sweep(self, label, probes, keep):
        for probe in probes:
            with self.subTest(label, probe=probe), \
                    mock.patch("broker.views.requests.get", return_value=self.raw_reply()):
                resp = self.client.get(probe)
                cc = resp.get("Cache-Control", "")
                self.assertNotIn("public", cc)
                if not keep or "/_share/" in probe:
                    self.assertNotIn("immutable", cc)
                if "immutable" in cc:
                    self.assertIn("Cookie", resp["Vary"])
                if resp.status_code == 404:
                    self.assertEqual(cc, "private, no-store")
                elif resp.status_code in (200, 304) and "/_share/" in probe:
                    self.assertIn(cc, ("private, no-cache", "private, no-store"))
                elif resp.status_code == 200:
                    self.assertTrue(cc.startswith("private"), cc)


def _leak(request, **kw):
    return HttpResponse(b"leak")


# T14: routes the inventory must catch, none of them in broker.urls, each
# with a path under /apps/ it really answers.
LEAKY_ROOTS = {
    "root re_path under apps/": ("/apps/cams/_leak", [re_path(r"^apps/(?P<x>.+)/_leak$", _leak)]),
    "nested include with empty prefixes": ("/apps/cams/_nested", [path("", include([path("", include([
        re_path(r"^apps/(?P<x>[^/]+)/_nested$", _leak)]))]))]),
    "include under apps/ outside broker.urls": ("/apps/cams/_side",
                                                [path("apps/", include([path("<slug:x>/_side", _leak)]))]),
    "broad root catch-all": ("/apps/cams/x", [re_path(r"^(?P<x>.*)$", _leak)]),
    "root converter": ("/apps/cams", [path("<slug:section>/<path:rest>", _leak)]),
    "alternation, a later branch": ("/apps/cams/_alt", [re_path(r"^media/|^apps/(?P<x>[^/]+)/_alt$", _leak)]),
    "alternation in a group": ("/apps/cams/_grp", [re_path(r"^(?:media|apps)/(?P<x>[^/]+)/_grp$", _leak)]),
    "unanchored root re_path": ("/apps/cams/_un", [re_path(r"apps/(?P<x>[^/]+)/_un$", _leak)]),
    "unanchored inside an include": ("/apps/cams/_inner", [path("", include([
        re_path(r"apps/(?P<x>[^/]+)/_inner$", _leak)]))]),
    "unanchored include prefix": ("/apps/cams/_inc", [re_path(r"pps/", include([path("<slug:x>/_inc", _leak)]))]),
}

class T14NegativeInventoryTests(SimpleTestCase):
    def test_t14_unclassified_routes_outside_broker_urls_fail_the_inventory(self):
        import importlib
        import sys
        import types

        from django.conf import settings

        root = importlib.import_module(settings.ROOT_URLCONF)
        for label, (probe, extra) in LEAKY_ROOTS.items():
            with self.subTest(label):
                first = types.ModuleType(f"leaky_first_{abs(hash(label))}")
                first.urlpatterns = list(extra) + list(root.urlpatterns)
                sys.modules[first.__name__] = first
                self.addCleanup(sys.modules.pop, first.__name__, None)
                self.assertIs(resolve(probe, urlconf=first.__name__).func, _leak)   # it really answers /apps/
                module = types.ModuleType(f"leaky_urls_{abs(hash(label))}")
                module.urlpatterns = list(root.urlpatterns) + list(extra)
                sys.modules[module.__name__] = module
                self.addCleanup(sys.modules.pop, module.__name__, None)
                with override_settings(ROOT_URLCONF=module.__name__):
                    found = apps_routes(get_resolver(module.__name__))
                    unknown = found - set(INVENTORY)
                    self.assertTrue(unknown, f"{label} wasn't caught")
                    self.assertTrue(all(cb.endswith("._leak") for _, cb in unknown), unknown)
                    with self.assertRaises(AssertionError):
                        check_inventory(self, get_resolver(module.__name__))

    def test_t14_a_route_moved_to_another_view_fails(self):
        import sys
        import types

        from broker import views

        module = types.ModuleType("moved_urls")
        module.urlpatterns = [path("apps/", include(([
            path("_nav/", views.navigate), path("_share/<str:sha>", _leak),
            path("<slug:app_id>/_bare/", views.bare), path("<slug:app_id>/_bare/<path:path>", views.bare),
            path("<slug:app_id>/_raw/<path:path>", views.raw), path("<slug:app_id>/_access", views.access),
            path("<slug:app_id>/", views.shell), path("<slug:app_id>/<path:path>", views.shell),
        ], "broker")))]
        sys.modules[module.__name__] = module
        self.addCleanup(sys.modules.pop, module.__name__, None)
        with self.assertRaises(AssertionError):
            check_inventory(self, get_resolver(module.__name__))
