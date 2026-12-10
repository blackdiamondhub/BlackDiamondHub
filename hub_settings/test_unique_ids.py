"""Every Settings page has unique element ids (#569).

Settings → Display had two ``id="dsp-pick"`` elements (the screensaver camera
pick and the photo file input), so ``getElementById`` handed the upload tile the
hidden input and tapping it did nothing. Scripts find their controls by id, so
a repeated id is a dead control waiting to happen on any page: walk every page
in the Settings sidebar and fail on the first repeat.
"""
from collections import Counter
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class _Ids(HTMLParser):
    """Element ids in the live document; <template> content isn't in it."""

    def __init__(self):
        super().__init__()
        self.ids, self.hrefs, self._template = [], [], 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "template":
            self._template += 1
        if self._template:
            return
        if a.get("id"):
            self.ids.append(a["id"])
        href = a.get("href") or ""
        if tag == "a" and href.startswith(("/settings/", "/display/settings/")):
            self.hrefs.append(href.split("#")[0].split("?")[0])

    def handle_endtag(self, tag):
        if tag == "template" and self._template:
            self._template -= 1


def parse(html):
    p = _Ids()
    p.feed(html)
    return p


def repeats(html):
    return sorted(i for i, n in Counter(parse(html).ids).items() if n > 1)


class UniqueIdTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser("admin", "a@example.com", "pw")
        self.client.force_login(user)

    def test_parser_sees_a_repeat(self):
        # Mutant guard: the check itself must catch the #569 shape.
        self.assertEqual(repeats('<input id="dsp-pick" type="hidden"><input id="dsp-pick" type="file">'),
                         ["dsp-pick"])
        self.assertEqual(repeats('<i id="a"></i><template><i id="a"></i></template>'), [])

    def test_display_settings_has_unique_ids(self):
        page = self.client.get(reverse("display_settings"))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(repeats(page.content.decode()), [])

    def test_every_settings_page_has_unique_ids(self):
        first = self.client.get("/settings/", follow=True)
        self.assertEqual(first.status_code, 200)
        pages = sorted(set(parse(first.content.decode()).hrefs) | {reverse("display_settings")})
        self.assertGreater(len(pages), 5, pages)
        for url in pages:
            with self.subTest(url=url):
                page = self.client.get(url, follow=True)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(repeats(page.content.decode()), [])
