"""Choose page (UX spec §2.4) in a real browser: the sticky search and room headers
must never cover a row. .hst-card clips, which made the card the sticky container
and pushed the search 62px down over the first room's rows.

The class check: at every width, after load, after scrolling and after a search,
every row whose checkbox is on screen is the topmost element at that checkbox.
"""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings, tag
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker import catalog, services
from broker.tests.test_ha_scope import FakeHA
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

from . import ha_access
from .models import HAInstance
from .test_ha_access_ui import SWITCH_PICK, fake_names

# Rows whose checkbox centre is inside the viewport (below the navbar) but under something else.
COVERED = """
const out = [];
document.querySelectorAll('.hc-row:not([hidden])').forEach(r => {
  const b = r.querySelector('input').getBoundingClientRect();
  const x = b.left + b.width / 2, y = b.top + b.height / 2;
  if (y < 62 || y > innerHeight - 1 || x < 0 || x > innerWidth) return;
  const top = document.elementFromPoint(x, y);
  if (!top || !r.contains(top)) out.push(r.title + ' under ' + (top ? (top.id || top.className || top.tagName) : 'nothing'));
});
return out;
"""
# The first room heading sits right under the search tools (no gap, no overlap).
FIRST = """
const t = document.getElementById('hc-tools').getBoundingClientRect();
const g = document.querySelector('.hc-group:not([hidden])').getBoundingClientRect();
return [Math.round(t.bottom), Math.round(g.top), document.documentElement.scrollWidth <= innerWidth];
"""


@tag("selenium")
@override_settings(**SUPERVISOR)
class ChoosePageLayoutTests(SupervisorMixin, CatalogTestCase, SeleniumTestCase):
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
        self.names = fake_names()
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
        self.served = catalog_data(version("1.0.0", permissions=["alerts", SWITCH_PICK]))
        catalog.refresh(force=True)
        services.install("hello")
        from broker.models import AppInstall
        line = next(ln for ln in ha_access.card(AppInstall.objects.get())["desc"]["lines"] if ln["kind"] == "chosen")
        self.url = self.live_server_url + line["url"]

    def check(self, label):
        self.assertEqual(self.browser.execute_script(COVERED), [], label)

    def test_no_row_is_ever_under_the_sticky_search_or_a_room_heading(self):
        browser = self.browser
        login_via_browser(browser, self.live_server_url)
        for w, h in ((390, 844), (1280, 800), (1920, 1080)):
            with self.subTest(width=w):
                browser.set_window_size(w, h)
                browser.get(self.url)
                WebDriverWait(browser, 15).until(EC.visibility_of_element_located((By.ID, "hc-q")))
                tools_bottom, first_top, fits = browser.execute_script(FIRST)
                self.assertLessEqual(abs(first_top - tools_bottom), 1, (w, tools_bottom, first_top))
                self.assertTrue(fits, w)
                self.check(f"{w} load")
                for y in (300, 1500, 6000):
                    browser.execute_script(f"window.scrollTo(0, {y})")
                    self.check(f"{w} scrolled {y}")
                browser.execute_script("window.scrollTo(0, 0)")
                q = browser.find_element(By.ID, "hc-q")
                q.send_keys("heater")
                WebDriverWait(browser, 5).until(EC.visibility_of_element_located((By.ID, "hc-clear")))
                self.check(f"{w} search")
                # The heater row is reachable: ticking it ticks it.
                box = browser.find_element(By.CSS_SELECTOR, "input[name=pick][value='switch.patio_heater']")
                box.click()
                self.assertTrue(box.is_selected(), w)
