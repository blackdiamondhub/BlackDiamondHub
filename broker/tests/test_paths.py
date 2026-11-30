"""broker.paths: what an app may name as one of its own pages."""
from django.test import SimpleTestCase

from broker import paths, remote

# Paths an app might send hoping the hub or a browser resolves them somewhere
# else (a hub page, another app, another host). Shared with the alerts.js and
# embed-host.js harness tests.
HOSTILE = [
    "/..", "/../settings/", "/x/../../settings/", "/x/..", "/./x", "/x/./y", "/x/.",
    "/%2e%2e/settings/", "/%2E%2E/settings/", "/.%2e/settings/", "/%2e./settings/", "/x/%2e/y",
    "/x%2f..%2fsettings/", "/x%2F..%2Fsettings/", "/x%5c..%5csettings/", "/x%5C/y",
    "/x%252e%252e/", "/x%00", "/x%0a", "/x%7f", "/%", "/x%zz", "/x%2",
    "/x\\..\\settings", "\\\\evil.example/", "/\\evil.example/",
    "//evil.example/", "/x//y", "///x",
    "http://evil.example/", "https://evil.example/", "javascript:alert(1)", "data:text/html,x",
    "/\tx", "/x\ty", "/x\ny", "/x\r\ny", "/x y", "/x\x00", "/x\x7f",
    "/_bare/x", "/_raw/x", "/_bdh/manifest", "/_nav/", "/_assist/x", "/_x",
    "/x#frag", "/x?a=1#f", '/x"y', "/x<y", "/x>y", "/x`y", "/x{y}",
    "/caf\u00e9", "/\uff0e\uff0e/settings/", "/x\u2215..\u2215y", "/x?q=\u00e9",
    "/" + "a" * 600, "x", "", None, 5, b"/x", ["/x"],
]

GOOD = {
    "/": "/",
    "/x/": "/x/",
    "/cameras/popup/front": "/cameras/popup/front",
    "/x/a.b/..c/c..": "/x/a.b/..c/c..",
    "/x?a=1&b=two": "/x?a=1&b=two",
    "/x/?q=a%20b": "/x/?q=a%20b",
    "/x/?q=a+b": "/x/?q=a%20b",
    "/x?next=/y&flag": "/x?next=%2Fy&flag=",
    "/x?": "/x",
    "/static/icon.png": "/static/icon.png",
    "/apps/other/": "/apps/other/",
}


class AppPathTests(SimpleTestCase):
    def test_hostile_paths_are_refused(self):
        for path in HOSTILE:
            with self.subTest(path=path):
                self.assertIsNone(paths.app_path(path))
                self.assertIsNone(paths.app_url("cams", path))
                self.assertIsNone(paths.app_url("cams", path, "/_bare"))
                self.assertIsNone(remote.page_url("cams", path))
                if not (isinstance(path, str) and path.startswith(("http://", "https://"))):
                    self.assertEqual(remote.raw_url("cams", path), "")

    def test_good_paths_are_canonical(self):
        for path, clean in GOOD.items():
            with self.subTest(path=path):
                self.assertEqual(paths.app_path(path), clean)
                self.assertEqual(paths.app_url("cams", path, "/_bare"), "/apps/cams/_bare" + clean)

    def test_other_apps_paths_stay_inside_the_app(self):
        self.assertEqual(paths.app_url("cams", "/apps/settings/"), "/apps/cams/apps/settings/")
        self.assertTrue(paths.is_app_url("/apps/cams/x/", "cams"))
        self.assertFalse(paths.is_app_url("/apps/cams/x/", "wifi"))
        self.assertFalse(paths.is_app_url("/apps/cams/_bare/x/", "cams"))
        self.assertFalse(paths.is_app_url("/apps/cams/../settings/", "cams"))

    def test_bad_app_ids_and_routes(self):
        for app_id in ("", "../x", "_nav", "a/b", "a b", None, "x" * 65):
            self.assertIsNone(paths.app_url(app_id, "/x"), app_id)
        self.assertIsNone(paths.app_url("cams", "/x", "/_bdh"))
        self.assertIsNone(paths.app_url("cams", "/x", "/.."))
