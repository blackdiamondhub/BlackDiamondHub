"""Screenshots of the SmartHQ account card, Machines card, Connectors line, When a cycle is done card and
the text-only pop-up (#592, ux.md §9) for UX review.

Skipped unless BDH_SHOTS=1: it needs Playwright and writes PNGs, so CI never runs it. Every shot is checked
like test_ha_access_shots (nothing overflows its card, no overlap, nothing under the fixed save bar, no
template text); problems are printed as "SHOT PROBLEMS [...]".

The live server listens on the container's own address and the browser opens it there, so the page sees
a home-network peer and host (the code box shows); the off-network shot adds a tunnel header instead.
"""
import os
import socket
import time
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings, tag
from django.urls import reverse

from appliances import connector_ops, registry
from appliances.models import ApplianceProposal
from broker.tests.base import make_install, reset_broker

from . import store, vault
from .models import AppSetting
from .test_account import LAUNDRY, PLUGINS, SERIALS, FakeApp, ge_manifest
from .test_ha_access_shots import FIXED_COVER, OVERFLOW, OVERLAP, TO_END

OUT = os.environ.get("BDH_SHOTS_OUT", "/w/out/shots")
TWO = [(1920, 1080), (390, 844)]
NAMES = ("Home Washer Dryer", "BDL Left", "BDL Right")
SCROLL_TO = """sel => { const el = document.querySelector(sel); if (!el) return false;
  let p = el.parentElement;
  while (p && p !== document.body) { const o = getComputedStyle(p).overflowY;
    if ((o === 'auto' || o === 'scroll') && p.scrollHeight > p.clientHeight) break; p = p.parentElement; }
  // Room below the last card, so a short page can still bring the card up under the navbar.
  const pad = document.createElement('div'); pad.style.height = '100vh';
  (p && p !== document.body ? p : document.body).appendChild(pad);
  const box = el.getBoundingClientRect(), top = 74;
  if (p && p !== document.body) p.scrollTop += box.top - top; else window.scrollBy(0, box.top - top);
  return true; }"""


class SlowApp(FakeApp):
    """A tap that takes a few seconds, so the spinner can be shot."""

    def __call__(self, install, method, path, payload, **kw):
        if payload.get("hook") == "account_accept":
            time.sleep(4)
        return super().__call__(install, method, path, payload, **kw)


@skipUnless(os.environ.get("BDH_SHOTS") == "1", "screenshots: set BDH_SHOTS=1 (needs Playwright)")
@tag("shots")
@override_settings(HUB_PLUGINS=PLUGINS, ALLOWED_HOSTS=["*"])
class AccountShots(StaticLiveServerTestCase):
    databases = {"default", "history"}
    host = socket.gethostbyname(socket.gethostname())

    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x05" * 32)))
        self.addCleanup(vault.set_provider, None)
        store.clear()
        self.addCleanup(store.clear)
        self.install = make_install("smarthq", manifest=ge_manifest())
        registry.record("smarthq", "", self.install.manifest)
        self.admin = get_user_model().objects.create_user("stefan", password="pw", is_staff=True,
                                                          is_superuser=True)
        self.client.login(username="stefan", password="pw")
        AppSetting.objects.create(app_id="smarthq", key="email", value="s@example.com")
        vault.set_secret("smarthq", "password", "pw-not-shown")
        self.app = SlowApp()
        for target, value in (("broker.remote.signed_request", self.app),
                              ("broker.remote.fetch_manifest", lambda install, **kw: None)):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        os.makedirs(OUT, exist_ok=True)
        self.enterContext(override_settings(TIME_ZONE="America/Vancouver"))
        # On a hub the catalog names the app; this test has no catalog.
        self.enterContext(mock.patch("broker.names._catalog_app",
                                     lambda app_id, data=None: {"name": "GE SmartHQ"} if app_id == "smarthq" else {}))
        # Playwright's sync API runs an event loop in this thread; the ORM calls here are still synchronous.
        self.enterContext(mock.patch.dict(os.environ, {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"}))
        from playwright.sync_api import sync_playwright

        self.pw = sync_playwright().start()
        self.addCleanup(self.pw.stop)
        self.browser = self.pw.chromium.launch()
        self.addCleanup(self.browser.close)
        # ORM calls under the running loop get their own connection; close it there, or teardown can't drop the db.
        from django.db import connections

        self.addCleanup(connections.close_all)
        self.problems = []

    def register(self):
        """The connector's three reports, as register() leaves them (the RPC is covered in test_account)."""
        from django.utils import timezone

        from appliances import bindings

        now = timezone.now()
        for serial, name in zip(SERIALS, NAMES):
            ApplianceProposal.objects.create(
                app_id="smarthq", local_id=serial, install_id=self.install.pk, publisher="", type=LAUNDRY,
                contract=bindings.contract_for(self.install, LAUNDRY), name=name,
                identity={"model": "PFQ97HSPV2RS"}, created=now, updated=now)

    def page(self, w, h, base=None, cookie=True, headers=None):
        base = base or self.live_server_url
        ctx = self.browser.new_context(viewport={"width": w, "height": h}, extra_http_headers=headers or {})
        if cookie:
            ctx.add_cookies([{"name": "sessionid", "value": self.client.cookies["sessionid"].value, "url": base}])
        return ctx.new_page()

    def check(self, pg, name, w):
        over = pg.evaluate("() => {" + OVERFLOW + "}")
        if over[0] or over[1]:
            self.problems.append((name, w, over))
        overlap = pg.evaluate("() => {" + OVERLAP + "}")
        if overlap:
            self.problems.append((name, w, "overlap", overlap[:5]))
        leaked = pg.evaluate("() => { const t = document.body.innerText;"
                             " return ['{#', '#}', '{%', '%}', '{{', '}}'].filter(x => t.includes(x)); }")
        if leaked:
            self.problems.append((name, w, "template text", leaked))

    def shoot(self, name, path, at="#account", sizes=TWO, act=None, base=None, cookie=True, end_check=True,
              headers=None):
        base = base or self.live_server_url
        for w, h in sizes:
            pg = self.page(w, h, base, cookie, headers)
            pg.goto(base + path)
            pg.wait_for_load_state("networkidle")
            pg.add_style_tag(content=".hst-dirty:not(.on){display:none!important} *{scroll-behavior:auto!important}")
            self.check(pg, name, w)
            if end_check:
                fixed = pg.evaluate("() => {" + TO_END + FIXED_COVER + "}")
                if fixed:
                    self.problems.append((name, w, "under fixed at end", fixed[:5]))
            if at:
                pg.wait_for_timeout(300)
                pg.evaluate("() => document.activeElement && document.activeElement.blur()")
                pg.evaluate(SCROLL_TO, at)
            if act:
                act(pg)
            pg.wait_for_timeout(300)
            if at and w < 600:
                # Phone: the card itself, whole (a short page can't scroll a tall card clear of the navbar).
                pg.add_style_tag(content=".navbar.fixed-top{visibility:hidden!important}")
                pg.locator(at).first.screenshot(path=f"{OUT}/{name}_{w}.png")
            else:
                pg.screenshot(path=f"{OUT}/{name}_{w}.png", full_page=False)
            pg.context.close()

    def settings_url(self):
        return reverse("hub_settings_app", args=["smarthq"])

    def state(self, **s):
        self.app.state = s

    def report(self):
        print("SHOT PROBLEMS", self.problems)

    def test_account_shots(self):
        url = self.settings_url()
        send = {"state": "needs_mfa", "mfa_stage": "send", "challenge": "c1", "purpose": "mfa"}
        code = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c2", "purpose": "mfa"}
        signed_in = {"state": "ok", "email": "s\u2022\u2022\u2022@example.com", "_machines": True}

        self.state(**send, mfa_reason="first")
        self.shoot("01_ready", url)
        self.app.result = {"outcome": "sent"}
        self.shoot("02_sending", url, act=lambda pg: (pg.click('[data-acct="mfa_send"]'), pg.wait_for_timeout(600)))
        self.state(**code, resend_at=time.time() + 40)
        self.shoot("03_code_sent", url, act=lambda pg: pg.fill("#sq-code", "482913"))
        self.state(**code, last_error="wrong_code")
        self.shoot("04_wrong_code", url)
        self.state(**send, last_error="expired")
        self.shoot("05_expired", url)
        self.state(state="finishing")
        self.shoot("06_finishing", url)
        self.state(state="mfa_locked", retry_at=time.time() + 1800)
        self.shoot("07_locked", url)
        self.state(**send, last_error="daily_limit", retry_at=time.time() + 6 * 3600)
        self.shoot("08_daily_limit", url)
        self.state(**send, last_error="too_soon", retry_at=time.time() + 420)
        self.shoot("09_too_soon", url)
        self.state(**code, last_error="busy", retry_at=time.time() + 300)
        self.shoot("10_busy", url)
        self.state(**send, mfa_reason="signed_out")
        self.shoot("11_sign_in_again", url)
        self.state(state="needs_terms", challenge="t1", purpose="terms")
        self.shoot("12_terms", url)
        self.state(**code)
        # Through the tunnel: a proxy header, so not the home network.
        self.shoot("13_off_home_network", url, headers={"CF-Connecting-IP": "203.0.113.9"})

        # Machines: signed out (in 01), none listening, one listening.
        self.register()
        self.state(**signed_in)
        self.shoot("14_machines_none_listening", url, at="#machines")
        connector_ops.connect(ApplianceProposal.objects.get(local_id=SERIALS[0]).pk, self.admin)
        self.shoot("15_signed_in_one_listening", url)
        self.shoot("16_machines_one_listening", url, at="#machines")
        self.shoot("17_when_done", url, at="#machines ~ .hst-card", sizes=[(1920, 1080), (1440, 900), (390, 844)])

        # A wall screen: the state, nothing to tap.
        from wallscreens.core import SESSION_DEVICE

        self.state(**send)
        s = self.client.session
        s[SESSION_DEVICE] = "wall-1"
        s.save()
        with mock.patch("wallscreens.core.lease_allows", return_value=True):
            self.shoot("18_wall_screen", url)
        s = self.client.session
        del s[SESSION_DEVICE]
        s.save()

        # Connectors: signed in, then needs sign-in again.
        conn = reverse("appliances_connectors")
        self.state(**signed_in)
        self.shoot("19_connectors_signed_in", conn, at=None)
        self.state(**send, mfa_reason="signed_out")
        self.shoot("20_connectors_sign_in_again", conn, at=None)
        self.report()

    def popup(self, name, path, night=False, cookie=True, **kw):
        alert = {"app": "smarthq", "key": "done:A1", "title": "Laundry done", "body": "BDL Left \u00b7 finished at 3:32 PM",
                 "message": "The laundry cycle has completed.", "embed_url": "", "ttl": 15, **kw}

        def act(pg):
            if night:
                pg.evaluate("() => document.body.classList.add('theme-night')")
            pg.evaluate("a => window.BDHAlerts.show(a)", alert)
            pg.wait_for_selector(".hub-alert.on", state="visible")
            pg.wait_for_timeout(500)

        self.shoot(name, path, at=None, sizes=TWO, act=act, cookie=cookie, end_check=False)

    def test_popup_shots(self):
        self.popup("21_popup_done_day", "/")
        self.popup("22_popup_done_night", "/", night=True)
        self.popup("23_popup_fault_day", "/", tone="warn", key="fault:A1", title="Laundry stopped",
                   body="BDL Left \u00b7 3:32 PM", message="The laundry cycle on BDL Left stopped: Door open.")
        self.popup("24_popup_fault_night", "/", night=True, tone="warn", key="fault:A1", title="Laundry stopped",
                   body="BDL Left \u00b7 3:32 PM", message="The laundry cycle on BDL Left stopped: Door open.")
        self.popup("25_popup_done_guest", "/", cookie=False)
        self.report()