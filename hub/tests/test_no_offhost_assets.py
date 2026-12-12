"""Hub pages load every stylesheet, script and font from the hub itself.

Bootstrap and Font Awesome used to come from cdn.jsdelivr.net and cdnjs. When the
CDN's name didn't resolve (one of jsdelivr's authoritative name servers answering
NXDOMAIN), the home page loaded with no Bootstrap: the Feedback modal sat open at the
bottom left, the header pills wrapped and the app sections were cut off. A hub page
must render with only the hub reachable, so nothing it loads may point off-host.

Two checks: the rendered pages (base.html and the main pages, guest and admin), and a
scan of every template and stylesheet the hub serves, apps' included, so a page this
test doesn't render can't bring a CDN back either.
"""
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.test import Client, SimpleTestCase, TestCase

ROOT = Path(settings.BASE_DIR)

# <link href=...> and <script src=...> in a template, whatever the attribute order.
TAG = re.compile(r"<(link|script)\b[^>]*>", re.I | re.S)
ATTR = re.compile(r"""\b(href|src)\s*=\s*["']?([^"'\s>]+)""", re.I)
# @import "x" / @import url(x) / url(x) in CSS.
CSS_REF = re.compile(r"""@import\s+(?:url\()?\s*["']?([^"')\s;]+)|url\(\s*["']?([^"')\s]+)""", re.I)

# Off-host loads in apps that ship from their own repos, waiting on a release there.
# Each entry is (app template path, URL). Remove it when the pinned app is fixed;
# test_known_exceptions_are_still_needed fails once it is.
KNOWN_OFFHOST = {
    ("inventory/add_item.html", "https://stackpath.bootstrapcdn.com/bootstrap/4.5.2/css/bootstrap.min.css"),
    ("inventory/edit.html", "https://stackpath.bootstrapcdn.com/bootstrap/4.5.2/css/bootstrap.min.css"),
}


def off_host(url):
    """True for a URL that names another host (http://x, https://x, //x)."""
    url = url.strip()
    if url.startswith(("data:", "#", "{")):
        return False
    parts = urlsplit(url)
    return bool(parts.netloc) or parts.scheme in ("http", "https")


class _Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and attrs.get("href"):
            self.urls.append(attrs["href"])
        elif tag == "script" and attrs.get("src"):
            self.urls.append(attrs["src"])


def asset_urls(html):
    parser = _Assets()
    parser.feed(html)
    return parser.urls


def _hub_app_labels():
    """Hub plugins, in this repo or installed for the site from their own repos."""
    return {spec.app.split(".")[-1] for spec in settings.HUB_PLUGINS}


def _served_template_dirs():
    yield ROOT / "templates"
    hub_apps = _hub_app_labels()
    for config in apps.get_app_configs():
        path = Path(config.path)
        # Django's own and third-party libraries' templates aren't hub pages.
        in_repo = ROOT in path.parents and "site-packages" not in path.parts
        if not (in_repo or config.label in hub_apps):
            continue
        if (path / "templates").is_dir():
            yield path / "templates"


def _served_stylesheets():
    for finder in finders.get_finders():
        for path, storage in finder.list(ignore_patterns=[]):
            if path.endswith(".css"):
                yield path, Path(storage.path(path))


class RenderedPagesTests(TestCase):
    GUEST_PAGES = ["/", "/accounts/login/"]
    ADMIN_PAGES = ["/", "/settings/location/", "/settings/home/", "/settings/quick/",
                   "/settings/apps/", "/settings/guests/", "/settings/preferences/", "/settings/away-home/",
                   "/settings/mcp/", "/settings/wall-screens/", "/appliances/", "/display/settings/"]
    MUST_RENDER = {"/", "/accounts/login/", "/settings/location/", "/settings/home/"}

    VENDORED = ("vendor/bootstrap-5.3.3/bootstrap.min.css",
                "vendor/bootstrap-5.3.3/bootstrap.bundle.min.js",
                "vendor/fontawesome-6.0.0-beta3/css/all.min.css")

    def assert_on_host(self, path, html):
        urls = asset_urls(html)
        for name in self.VENDORED:
            self.assertIn(static(name), urls, f"{path} doesn't load {name} from /static/")
        for url in urls:
            self.assertFalse(off_host(url), f"{path} loads {url} from another host; serve it from /static/")

    def setUp(self):
        # A page that can't render here (no supervisor, no Home Assistant) is skipped, not an error.
        self.client = Client(raise_request_exception=False)

    def check(self, pages):
        for path in pages:
            with self.subTest(page=path):
                resp = self.client.get(path)
                if path in self.MUST_RENDER:
                    self.assertEqual(resp.status_code, 200, path)
                if resp.status_code == 200 and "html" in resp.get("Content-Type", ""):
                    self.assert_on_host(path, resp.content.decode())

    def test_guest_pages(self):
        self.check(self.GUEST_PAGES)

    def test_admin_pages(self):
        User.objects.create_user("admin", password="pw", is_staff=True, is_superuser=True)
        self.client.login(username="admin", password="pw")
        self.check(self.ADMIN_PAGES)

    def test_the_check_catches_a_cdn(self):
        ok = "".join(f'<link rel="stylesheet" href="{static(n)}">' for n in self.VENDORED)
        self.assert_on_host("/x", ok)
        html = ok + '<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>'
        with self.assertRaisesRegex(AssertionError, "from another host"):
            self.assert_on_host("/x", html)
        with self.assertRaisesRegex(AssertionError, "doesn't load"):
            self.assert_on_host("/x", ok.replace("bootstrap.bundle.min.js", "x.js"))
        for url in ("//cdnjs.cloudflare.com/a.css", "http://example.com/a.js"):
            self.assertTrue(off_host(url), url)
        for url in ("/static/a.css", "a.css", "../webfonts/x.woff2", "data:font/woff2;base64,AA"):
            self.assertFalse(off_host(url), url)


def offhost_template_refs():
    """(template path under its templates dir, URL) for every off-host load, and the count scanned."""
    found, scanned = set(), 0
    for root in _served_template_dirs():
        for path in root.rglob("*.html"):
            scanned += 1
            text = path.read_text(encoding="utf-8")
            urls = [url for tag in TAG.finditer(text) for _attr, url in ATTR.findall(tag.group(0))]
            urls += [m.group(1) or m.group(2) for m in CSS_REF.finditer(text)]
            found |= {(path.relative_to(root).as_posix(), url) for url in urls if off_host(url)}
    return found, scanned


class ServedSourcesTests(SimpleTestCase):
    def test_templates_load_nothing_off_host(self):
        found, scanned = offhost_template_refs()
        self.assertGreater(scanned, 50)
        self.assertEqual(found - KNOWN_OFFHOST, set(), "templates loading from another host; serve it from /static/")

    def test_known_exceptions_are_still_needed(self):
        found, _scanned = offhost_template_refs()
        installed = {entry for entry in KNOWN_OFFHOST if apps.is_installed(entry[0].split("/")[0])}
        self.assertEqual(installed - found, set(), "fixed upstream: remove these from KNOWN_OFFHOST")

    def test_stylesheets_import_nothing_off_host(self):
        scanned = 0
        for name, path in _served_stylesheets():
            scanned += 1
            for match in CSS_REF.finditer(path.read_text(encoding="utf-8", errors="replace")):
                url = match.group(1) or match.group(2)
                with self.subTest(stylesheet=name, url=url):
                    self.assertFalse(off_host(url), f"{name} loads {url} from another host")
        self.assertGreater(scanned, 5)

    def test_vendored_files_are_served(self):
        for name in ("vendor/bootstrap-5.3.3/bootstrap.min.css",
                     "vendor/bootstrap-5.3.3/bootstrap.bundle.min.js",
                     "vendor/fontawesome-6.0.0-beta3/css/all.min.css",
                     "vendor/fontawesome-6.0.0-beta3/webfonts/fa-solid-900.woff2",
                     "vendor/fontawesome-6.0.0-beta3/webfonts/fa-regular-400.woff2",
                     "vendor/fontawesome-6.0.0-beta3/webfonts/fa-brands-400.woff2"):
            with self.subTest(name=name):
                self.assertIsNotNone(finders.find(name), f"{name} isn't in the hub's static files")
