"""The Home Assistant access screens in a real browser (UX review of the
screenshots). Each check is a class rule, run on every screen that shows
Home Assistant lines:

- every warning line ("Includes heating...", "Opens things to the
  outside.", "Includes automations...") and its icon is amber #fcd34d.
  A shared ".hst-row .lbl small" rule out-ranked ".ha-card .ha-warn", so
  the lines rendered grey while the markup looked right;
- scrolled to the end, no button, link or switch is under a fixed element:
  the page pads its bottom so the last control clears the save bar (rule 41;
  the bar covered the last row's buttons on phones);
- folded rows and the mode card's app rows are at least 56 px tall.
"""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings, tag
from django.urls import reverse

from broker import catalog, services
from broker.tests.test_ha_scope import FakeHA
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

from . import ha_access
from .models import HAInstance
from .test_ha_access_ui import fake_names

WARNED = ["alerts", "ha.call:climate.set_temperature@climate.lounge", "ha.call:cover.open_cover@cover.patio_door",
          "ha.call:switch.turn_on@switch.patio_heater", "ha.call:switch.turn_off@pick:switch.*",
          "ha.call:input_boolean.turn_on@input_boolean.guest_mode"]

AMBER = "rgb(252, 211, 77)"

# [text, colour, icon colour] for every warning line on the page.
WARNINGS = """
return Array.from(document.querySelectorAll('.ha-warn')).map(w => {
  const i = w.querySelector('i');
  return [w.textContent.trim().slice(0, 40), getComputedStyle(w).color, i ? getComputedStyle(i).color : 'no icon'];
});
"""

# Buttons, links and switches on screen whose centre is under a fixed element
# that doesn't contain them (the save bar over the last row, rule 41).
COVERED = """
const out = [];
document.querySelectorAll('a[href], button, .hst-tog, summary').forEach(el => {
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height) return;
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  if (y < 62 || y > innerHeight - 1 || x < 0 || x > innerWidth) return;
  const top = document.elementFromPoint(x, y);
  if (!top || el.contains(top) || top.contains(el)) return;
  for (let p = top; p && p !== document.body; p = p.parentElement) {
    if (getComputedStyle(p).position === 'fixed' && !p.contains(el)) {
      out.push((el.textContent || el.className).trim().slice(0, 30) + ' under ' + (p.id || p.className));
      return;
    }
  }
});
return out;
"""

# Scroll the window and every scrolling element to its end.
TO_END = """
window.scrollTo(0, document.documentElement.scrollHeight);
document.querySelectorAll('*').forEach(el => {
  const o = getComputedStyle(el).overflowY;
  if ((o === 'auto' || o === 'scroll') && el.scrollHeight > el.clientHeight) el.scrollTop = el.scrollHeight;
});
"""

HEIGHTS = """
return Array.from(document.querySelectorAll(arguments[0])).filter(e => e.offsetParent)
  .map(e => [(e.textContent || '').trim().slice(0, 30), Math.round(e.getBoundingClientRect().height)]);
"""


@tag("selenium")
@override_settings(**SUPERVISOR)
class HaAccessLookTests(SupervisorMixin, CatalogTestCase, SeleniumTestCase):
    def setUp(self):
        super().setUp()
        self.sup.token_ids = True
        self.sup.image_for = lambda app_id, v: version(v)["image"]
        for target, fn in (("broker.services.sleep", lambda s: None),
                           ("broker.remote.fetch_manifest", lambda install, **kw: None),
                           ("hub_settings.ha.default_id", lambda: "ha"),
                           ("hub_settings.ha.exists", lambda i: i == "ha")):
            p = mock.patch(target, fn)
            p.start()
            self.addCleanup(p.stop)
        self.names = fake_names(rooms=2, per_room=5, no_room=5)
        self.names.things["climate.lounge"] = {"id": "climate.lounge", "name": "Lounge", "room": "Lounge",
                                               "device_id": "", "device_class": "", "domain": "climate",
                                               "found": True}
        self.names.things["cover.patio_door"] = {"id": "cover.patio_door", "name": "Patio Door", "room": "Deck",
                                                 "device_id": "", "device_class": "door", "domain": "cover",
                                                 "found": True}
        self.names.things["input_boolean.guest_mode"] = {
            "id": "input_boolean.guest_mode", "name": "Guest mode", "room": "", "device_id": "",
            "device_class": "", "domain": "input_boolean", "found": True}
        self.ha = FakeHA()
        for eid in self.names.things:
            self.ha.add(eid)
        for name in ("get_entity_state", "get_entity_states", "ws_commands", "post_service", "call_service"):
            p = mock.patch(f"bdh_sdk.ha.{name}", getattr(self.ha, name))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch("hub_settings.ha_access._load_names", lambda inst: self.names)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("hub_settings.ha_access._probe", lambda inst: self.names.things_ok)
        p.start()
        self.addCleanup(p.stop)
        ha_access.forget_names()
        self.addCleanup(ha_access.forget_names)
        HAInstance.objects.get_or_create(id="ha", defaults={"name": "Home", "url": "http://ha.test:8123"})
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True, is_superuser=True)
        self.served = catalog_data(version("1.0.0", permissions=WARNED))
        catalog.refresh(force=True)
        login_via_browser(self.browser, self.live_server_url)

    def open(self, name, *args):
        self.browser.get(self.live_server_url + reverse(name, args=args))

    def assert_amber(self, label, at_least):
        warnings = self.browser.execute_script(WARNINGS)
        self.assertGreaterEqual(len(warnings), at_least, (label, warnings))
        bad = [w for w in warnings if w[1] != AMBER or w[2] != AMBER]
        self.assertEqual(bad, [], label)

    def test_every_warning_line_is_amber_on_every_screen(self):
        self.open("hub_settings_store_app", "hello")
        self.assert_amber("install", 3)
        services.install("hello")
        self.open("hub_settings_app_manage", "hello")
        self.assert_amber("manage", 3)
        self.served = catalog_data(version("2.0.0", permissions=[*WARNED, "ha.call:light.turn_on@light.hall"]),
                                   version("1.0.0", permissions=WARNED))
        catalog.refresh(force=True)
        self.open("hub_settings_app_manage", "hello")
        self.assertIn('id="review"', self.browser.page_source)
        self.assert_amber("update review", 3)

    def test_the_save_bar_never_covers_a_control(self):
        from broker.models import AppInstall

        services.install("hello")
        choose = next(ln for ln in ha_access.card(AppInstall.objects.get())["desc"]["lines"]
                      if ln["kind"] == "chosen")["url"]
        browser = self.browser
        for (w, h), (page, toggle) in (
                (size, screen) for size in ((390, 844), (1280, 800), (1920, 1080))
                for screen in ((reverse("hub_settings_app_manage", args=["hello"]), "#ha .hst-tog input"),
                               (choose, ".hc-row input"))):
            with self.subTest(width=w, page=page):
                browser.set_window_size(w, h)
                browser.get(self.live_server_url + page)
                self.assertEqual(browser.execute_script("return document.querySelectorAll('.hst-dirty.on').length"), 0,
                                 "the save bar shows on load")
                browser.execute_script(f"document.querySelector('{toggle}').click()")
                self.assertEqual(browser.execute_script("return document.querySelectorAll('.hst-dirty.on').length"), 1)
                browser.execute_script(TO_END)
                browser.execute_script("return new Promise(r => setTimeout(r, 350))")
                self.assertEqual(browser.execute_script(COVERED), [], w)

    def test_folds_and_mode_rows_are_56_px(self):
        services.install("hello")
        for w, h in ((390, 844), (1920, 1080)):
            with self.subTest(width=w):
                self.browser.set_window_size(w, h)
                self.open("hub_settings_ha")
                rows = self.browser.execute_script(HEIGHTS, "details.ha-fold > summary, #ha-mode .hm-link")
                self.assertGreaterEqual(len(rows), 3, rows)
                self.assertEqual([r for r in rows if r[1] < 56], [], w)
                self.open("hub_settings_app_manage", "hello")
                rows = self.browser.execute_script(HEIGHTS, "#ha details.ha-fold > summary")
                self.assertEqual([r for r in rows if r[1] < 56], [], w)
