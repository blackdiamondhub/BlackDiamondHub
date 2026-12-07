"""Settings page: "text" settings (bdh-sdk Setting(type=TEXT)) and the site-facts note.

blackdiamondhub/bdh-app-voice#41, design v2 items 2, 4 and 5. The server is the
authority: every save goes through the SDK's ``Setting.parse`` (normalize_text's
rules), with or without the page's JS.
"""
import re
from unittest import mock

from bdh_sdk.plugins import INT, SECRET, STR, TEXT
from bdh_sdk.settings import app_setting
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from hub.plugins import PluginSpec, Setting

from . import site_facts, store, vault
from .models import AppSecret, AppSetting

PLACEHOLDER = 'e.g. A <b>cabin</b> & "lodge"'
TEXTY = PluginSpec(
    id="texty",
    app="texty",
    settings=(
        Setting("about", "About this place", type=TEXT, default="", max_length=300,
                placeholder=PLACEHOLDER, help="Help <i>here</i>.", site_facts_note=True),
        Setting("idle", "Idle after", type=INT, default=5, minimum=1, maximum=60),
        Setting("title", "Title", default="Hello"),
        Setting("api_key", "API key", type=SECRET),
    ),
)
# A non-voice app with the note on a plain row, and one with the note off.
NOTED = PluginSpec(id="noted", app="noted", settings=(
    Setting("greeting", "Greeting", type=STR, default="Hi", site_facts_note=True),
))
PLAIN = PluginSpec(id="plain", app="plain", settings=(
    Setting("about", "About", type=TEXT, default="", max_length=20),
))
# The note on a secret row; two text rows whose first key would break a CSS selector.
SECRETY = PluginSpec(id="secrety", app="secrety", settings=(
    Setting("token", "Token", type=SECRET, site_facts_note=True),
))
ODD_KEY = 'a"b]\\c'
QUOTED = PluginSpec(id="quoted", app="quoted", settings=(
    Setting(ODD_KEY, "First", type=TEXT, default="", max_length=50),
    Setting("second", "Second", type=TEXT, default="", max_length=50),
))
PLUGINS = tuple(settings.HUB_PLUGINS) + (TEXTY, NOTED, PLAIN, SECRETY, QUOTED)
URL = "/settings/app/texty/"
LOCATION = {"name": "Sun Peaks", "region": "British Columbia", "country": "Canada",
            "latitude": 50.88, "longitude": -119.89, "timezone": "America/Vancouver"}
KEY = b"\x07" * 32


def _textarea(html):
    """The text setting's textarea element (opening tag, value)."""
    m = re.search(r'(<textarea[^>]*id="hst-text-1"[^>]*>)(.*?)</textarea>', html, re.S)
    assert m, "no textarea"
    return m.group(1), m.group(2)


@override_settings(HUB_PLUGINS=PLUGINS, HUB_BRAND={"name": "Pine Cabin"})
class TextSettingTests(TestCase):
    def setUp(self):
        store.clear()
        self.addCleanup(store.clear)
        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        User = get_user_model()
        self.staff = User.objects.create_user("staff", password="pw", is_staff=True)
        self.user = User.objects.create_user("user", password="pw")

    def post(self, url=URL, **overrides):
        data = {"about": "", "idle": "5", "title": "Hello", "api_key": ""}
        data.update(overrides)
        return self.client.post(url, {k: v for k, v in data.items() if v is not None})

    # -- who may ----------------------------------------------------------------

    def test_staff_only_save_and_reset(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(URL).status_code, 302)
        self.assertEqual(self.post(about="Nope").status_code, 302)
        AppSetting.objects.create(app_id="texty", key="about", value="Kept")
        self.assertEqual(self.client.post(URL, {"_use_default": "about"}).status_code, 302)
        self.client.logout()
        self.assertEqual(self.post(about="Nope").status_code, 302)
        self.assertEqual(list(AppSetting.objects.values_list("key", "value")), [("about", "Kept")])

    # -- the row ----------------------------------------------------------------

    def test_row_renders_field_counter_and_script(self):
        self.client.force_login(self.staff)
        html = self.client.get(URL).content.decode()
        tag, value = _textarea(html)
        self.assertIn('data-bdh-text', tag)
        self.assertIn('data-max-length="300"', tag)
        self.assertIn('name="about"', tag)
        self.assertNotIn("maxlength", tag.lower())  # never cut a paste in the browser
        self.assertEqual(value, "")
        self.assertIn('data-bdh-text-count="hst-text-1" aria-hidden="true">0 / 300<', html)
        self.assertIn('data-bdh-text-live="hst-text-1" aria-live="polite"', html)
        self.assertRegex(html, r'data-bdh-text-breaks="hst-text-1" hidden>')
        self.assertIn('src="/static/sdk/bdh/textsetting.js"', html)

    def test_no_script_without_a_text_setting(self):
        self.client.force_login(self.staff)
        self.assertNotRegex(self.client.get("/settings/app/noted/").content.decode(), r'<script[^>]*textsetting\.js')

    def test_label_help_and_placeholder_are_escaped(self):
        self.client.force_login(self.staff)
        html = self.client.get(URL).content.decode()
        tag, _value = _textarea(html)
        self.assertIn('placeholder="e.g. A &lt;b&gt;cabin&lt;/b&gt; &amp; &quot;lodge&quot;"', tag)
        self.assertIn("Help &lt;i&gt;here&lt;/i&gt;.", html)
        self.assertNotIn("<b>cabin</b>", html)

    def test_saved_value_is_escaped(self):
        AppSetting.objects.create(app_id="texty", key="about", value='</textarea><script>alert(1)</script>')
        self.client.force_login(self.staff)
        html = self.client.get(URL).content.decode()
        self.assertNotIn("<script>alert(1)", html)
        _tag, value = _textarea(html)
        self.assertEqual(value, "&lt;/textarea&gt;&lt;script&gt;alert(1)&lt;/script&gt;")

    def test_counter_starts_at_the_saved_length_in_code_points(self):
        AppSetting.objects.create(app_id="texty", key="about", value="Ski 🎿 lodge")
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(URL), ">11 / 300<")

    def test_counter_on_a_refused_post_counts_the_cleaned_text(self):
        # Without JS the counter must agree with the error: cleaned length, not raw.
        self.client.force_login(self.staff)
        raw = "  " + "a" * 305 + "\r\n\r\n   "
        r = self.post(about=raw)
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, ">305 / 300<", status_code=400)
        self.assertContains(r, "Too long: 305 characters, 300 at most.", status_code=400)

    def test_ids_never_come_from_the_key(self):
        """A key with a quote or bracket (the SDK allows any key) must not reach an id or a
        data attribute that textsetting.js puts in a CSS selector; the names stay the keys."""
        self.client.force_login(self.staff)
        html = self.client.get("/settings/app/quoted/").content.decode()
        tags = re.findall(r"<textarea[^>]*>", html)
        self.assertEqual(len(tags), 2)
        self.assertIn('id="hst-text-1" name="a&quot;b]\\c"', tags[0])
        self.assertIn('id="hst-text-2" name="second"', tags[1])
        self.assertIn('<label class="lbl" for="hst-text-1">', html)
        for attr in ("count", "live", "breaks"):
            self.assertEqual(re.findall(rf'data-bdh-text-{attr}="([^"]*)"', html), ["hst-text-1", "hst-text-2"])
        self.assertNotRegex(html, r'id="hs-a')
        r = self.client.post("/settings/app/quoted/", {ODD_KEY: " one ", "second": "two"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(dict(AppSetting.objects.filter(app_id="quoted").values_list("key", "value")),
                         {ODD_KEY: "one", "second": "two"})

    # -- saving: the server is the authority -----------------------------------

    def test_direct_post_is_cleaned_like_the_sdk(self):
        self.client.force_login(self.staff)
        raw = "  A ski-in\r\nhome.\tGuests\u2028are \u202evisitors\u0007.  "
        self.assertRedirects(self.post(about=raw), URL + "?saved=1")
        stored = AppSetting.objects.get(app_id="texty", key="about").value
        self.assertEqual(stored, "A ski-in home. Guests are visitors.")
        from bdh_sdk.settings import normalize_text

        self.assertEqual(stored, normalize_text(raw, 300))
        self.assertEqual(app_setting("texty", "about", ""), stored)

    def test_limit_counts_cleaned_code_points(self):
        self.client.force_login(self.staff)
        at_limit = "🎿" * 300
        self.assertRedirects(self.post(about=at_limit), URL + "?saved=1")
        self.assertEqual(AppSetting.objects.get(key="about").value, at_limit)
        # Whitespace that cleaning removes doesn't count.
        spaced = "\n\n  " + "a" * 150 + " \r\n\t " + "b" * 149 + "   "
        self.assertRedirects(self.post(about=spaced), URL + "?saved=1")
        self.assertEqual(len(AppSetting.objects.get(key="about").value), 300)

    def test_empty_saves_nothing(self):
        self.client.force_login(self.staff)
        self.assertRedirects(self.post(about=" \r\n\t "), URL + "?saved=1")
        self.assertFalse(AppSetting.objects.filter(key="about").exists())

    def test_too_long_is_refused_keeps_input_and_writes_nothing(self):
        AppSetting.objects.create(app_id="texty", key="title", value="Before")
        shown = {"switch": 0}

        def switch(request, app_id):
            shown["switch"] += 1
            return True

        card = {"eligible": True, "parts": [], "enabled": True, "shared": False}
        self.client.force_login(self.staff)
        too_long = "x" * 300 + " <b>301</b>"
        with mock.patch("hub_settings.guests_views.card", return_value=card), \
                mock.patch("hub_settings.guests_views.save_app_switch", side_effect=switch):
            response = self.post(about=too_long, idle="9", title="After", api_key="s3cret",
                                 guests_card="1", guests="on")
            self.assertEqual(response.status_code, 400)
            html = response.content.decode()
            self.assertIn("Not saved. Some values need fixing; nothing on this page changed.", html)
            self.assertIn("Too long: 311 characters, 300 at most.", html)
            tag, value = _textarea(html)
            self.assertIn("hst-in area bad", tag)
            self.assertEqual(value, "x" * 300 + " &lt;b&gt;301&lt;/b&gt;")  # kept as typed, escaped
            self.assertIn(">311 / 300<", html)
            self.assertIn('value="9"', html)  # the other rows keep what was typed too
            self.assertNotIn("s3cret", html)  # but never a secret
            self.assertEqual(shown["switch"], 0)
            # Positive control: the same page saves everything once the text fits.
            self.assertRedirects(self.post(about="Fits.", idle="9", title="After", api_key="s3cret",
                                           guests_card="1", guests="on"), URL + "?saved=1")
            self.assertEqual(shown["switch"], 1)
        self.assertEqual(AppSetting.objects.get(key="idle").value, 9)

    def test_refused_save_leaves_every_row_alone(self):
        AppSetting.objects.create(app_id="texty", key="title", value="Before")
        AppSetting.objects.create(app_id="texty", key="about", value="Old text.")
        self.client.force_login(self.staff)
        before = sorted(AppSetting.objects.values_list("app_id", "key", "value"))
        response = self.post(about="y" * 301, idle="9", title="After", api_key="s3cret")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(sorted(AppSetting.objects.values_list("app_id", "key", "value")), before)
        self.assertFalse(AppSecret.objects.exists())

    def test_reset_returns_to_the_fallback(self):
        self.client.force_login(self.staff)
        self.post(about="Saved text.")
        self.assertContains(self.client.get(URL), 'name="_use_default" value="about"')
        self.assertRedirects(self.client.post(URL, {"_use_default": "about"}), URL + "?saved=1")
        self.assertFalse(AppSetting.objects.filter(key="about").exists())
        self.assertEqual(app_setting("texty", "about", ""), "")
        self.assertNotContains(self.client.get(URL), 'name="_use_default" value="about"')


@override_settings(HUB_PLUGINS=PLUGINS)
class SiteFactsNoteTests(TestCase):
    """Design v2 item 4: the hub's own name and General -> City, four states, escaped."""

    def setUp(self):
        store.clear()
        self.addCleanup(store.clear)
        self.staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(self.staff)

    def note(self, url=URL):
        html = self.client.get(url).content.decode()
        m = re.search(r'<div class="hst-tnote" data-site-facts>.*?<span>(.*?)</span>', html, re.S)
        return m.group(1) if m else None

    def located(self, **parts):
        AppSetting.objects.create(app_id="hub", key="location", value={**LOCATION, **parts})
        store.clear()

    def test_both(self):
        self.located()
        with self.settings(HUB_BRAND={"name": "Pine Cabin"}):
            self.assertEqual(self.note(), "The assistant already knows the name, <b>Pine Cabin</b>, "
                                          "and the city, <b>Sun Peaks, British Columbia, Canada</b>.")

    def test_name_only(self):
        with self.settings(HUB_BRAND={"name": "Pine Cabin"}):
            self.assertEqual(self.note(), "The assistant already knows the name, <b>Pine Cabin</b>.")

    def test_city_only_when_the_brand_is_the_product_default(self):
        from bdh_sdk.branding import DEFAULT_NAME

        self.located()
        for brand in ({}, {"name": DEFAULT_NAME}, {"name": "  "}):
            with self.subTest(brand=brand), self.settings(HUB_BRAND=brand):
                self.assertEqual(self.note(), "The assistant already knows the city, "
                                              "<b>Sun Peaks, British Columbia, Canada</b>.")

    def test_neither_shows_no_note(self):
        with self.settings(HUB_BRAND={}):
            self.assertIsNone(self.note())
            self.assertNotIn("already knows", self.client.get(URL).content.decode())

    def test_values_are_escaped_cleaned_and_capped(self):
        self.located(name='<img src=x onerror="alert(1)">', region="", country="")
        with self.settings(HUB_BRAND={"name": "  Pine\n\tCabin <script>x</script> " + "z" * 100}):
            note = self.note()
            self.assertEqual(site_facts.name(), ("Pine Cabin <script>x</script> " + "z" * 100)[:80])
        self.assertNotIn("<img", note)
        self.assertNotIn("<script>", note)
        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", note)
        name = re.search(r"name, <b>(.*?)</b>", note).group(1)
        self.assertTrue(name.startswith("Pine Cabin &lt;script&gt;x&lt;/script&gt; zzz"))

    def test_shown_on_a_non_voice_app_on_any_type(self):
        self.located()
        with self.settings(HUB_BRAND={"name": "Pine Cabin"}):
            self.assertIn("Pine Cabin", self.note("/settings/app/noted/"))

    def test_off_unless_the_setting_asks(self):
        self.located()
        with self.settings(HUB_BRAND={"name": "Pine Cabin"}):
            self.assertIsNone(self.note("/settings/app/plain/"))

    def test_shown_on_a_secret_row_without_its_value(self):
        self.located()
        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        self.client.post("/settings/app/secrety/", {"token": "s3cret-value-xyz"})
        self.assertIn("token", vault.names("secrety"))
        with self.settings(HUB_BRAND={"name": "Pine Cabin"}):
            html = self.client.get("/settings/app/secrety/").content.decode()
            self.assertEqual(self.note("/settings/app/secrety/"),
                             "The assistant already knows the name, <b>Pine Cabin</b>, "
                             "and the city, <b>Sun Peaks, British Columbia, Canada</b>.")
        self.assertNotIn("s3cret-value-xyz", html)
        row = re.search(r'<div class="hst-row secret">(?:(?!class="hst-row).)*data-site-facts', html, re.S)
        self.assertIsNotNone(row, "the note is inside the secret row")

    def test_unreadable_sources_give_no_note_and_the_page_still_loads(self):
        with mock.patch("bdh_sdk.branding.brand", side_effect=RuntimeError("boom")), \
                mock.patch("bdh_sdk.location.location", side_effect=RuntimeError("boom")):
            self.assertEqual(self.client.get(URL).status_code, 200)
            self.assertIsNone(self.note())
