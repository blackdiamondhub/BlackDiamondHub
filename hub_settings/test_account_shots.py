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


DESCRIPTION = "Shows a message on the wall screens when a laundry cycle finishes."
HELP = {  # ux.md v5.4 §2, §2.1 (the connector's manifest carries these at M4)
    "email": "The email you sign in to the SmartHQ app with. The hub only reads the machines: it can't start, stop "
             "or change them.",
    "password": "Kept encrypted on the hub and never shown again. After saving, sign in under SmartHQ account below.",
    "message": "Shown when a cycle finishes. To say which machine, add {machine}: \"The laundry cycle on {machine} "
               "has completed.\" becomes \"The laundry cycle on BDL Left has completed.\"",
    "show_on_screens": "Pops the message up on the wall screens for 15 seconds or until someone taps Dismiss. At "
                       "night it doesn't light up a dark screen.",
}
DAY = "2026-12-21T14:20:00Z"  # the homepage clock and theme run in the hub's zone (UTC in this container)
NIGHT = "2026-12-21T21:40:00Z"
TZ = "America/Phoenix"  # the Sun Peaks console's MST


def shots_manifest():
    m = ge_manifest()
    for s in m["settings"]:
        s["help"] = HELP.get(s["key"], "")
    return m


class SlowApp(FakeApp):
    """A tap that takes a few seconds, so the spinner can be shot; ``fail`` makes the next tap's dispatch fail.
    Every ``account`` read brings a new challenge, as the connector's does (review R1: a redraw after a tap
    gets a challenge it can tap)."""

    fail = None
    then = None  # the state a failed tap leaves behind (it reached the app, which moved on)
    mint = True
    minted = 0

    def __call__(self, install, method, path, payload, **kw):
        if payload.get("hook") == "account" and self.mint and self.state.get("challenge"):
            SlowApp.minted += 1
            self.state = {**self.state, "challenge": f"m{SlowApp.minted}"}
        if payload.get("hook") == "account_accept":
            if self.fail is not None:
                self.calls.append(dict(payload))
                if self.then is not None:
                    self.state = dict(self.then)
                raise self.fail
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
        self.install = make_install("smarthq", manifest=shots_manifest())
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
                                     lambda app_id, data=None: {"name": "GE SmartHQ", "description": DESCRIPTION} if app_id == "smarthq" else {}))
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

    def page(self, w, h, base=None, cookie=True, headers=None, clock=None, init=None):
        base = base or self.live_server_url
        ctx = self.browser.new_context(viewport={"width": w, "height": h}, extra_http_headers=headers or {},
                                       timezone_id=TZ)
        if cookie:
            ctx.add_cookies([{"name": "sessionid", "value": self.client.cookies["sessionid"].value, "url": base}])
        pg = ctx.new_page()
        if init:
            pg.add_init_script(init)
        if clock:
            pg.clock.set_fixed_time(clock)  # a real day or night clock: the page picks its own theme
        return pg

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
              headers=None, clock=None, full=False, init=None):
        base = base or self.live_server_url
        for w, h in sizes:
            pg = self.page(w, h, base, cookie, headers, clock, init)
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
            if full:
                # The page scrolls inside its content box, not the window: grow the window to the content.
                tall = pg.evaluate("() => { let m = document.documentElement.scrollHeight;"
                                   " document.querySelectorAll('*').forEach(e => { const o = getComputedStyle(e).overflowY;"
                                   " if ((o === 'auto' || o === 'scroll') && e.scrollHeight > e.clientHeight)"
                                   " m = Math.max(m, e.getBoundingClientRect().top + e.scrollHeight + 24); }); return m; }")
                pg.set_viewport_size({"width": w, "height": int(tall)})
                pg.wait_for_timeout(300)
                pg.screenshot(path=f"{OUT}/{name}_{w}.png", full_page=True)
            elif at and w < 600:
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
        from broker import remote

        from . import account

        url = self.settings_url()
        send = {"state": "needs_mfa", "mfa_stage": "send", "challenge": "c1", "purpose": "mfa"}
        signed_in = {"state": "ok", "email": "s\u2022\u2022\u2022@example.com", "_machines": True}
        n = iter(range(2, 100))

        def code(**s):  # a fresh challenge each time: a tapped one is never re-armed (A4)
            return {"state": "needs_mfa", "mfa_stage": "code", "challenge": f"c{next(n)}", "purpose": "mfa", **s}

        self.state(**send, mfa_reason="first")
        self.shoot("01_ready", url)
        # The page as it opens at the top: the heading and Save under the navbar (ux review U5).
        self.shoot("01a_ready_top", url, at=None, sizes=[(1920, 1080)],
                   act=lambda pg: pg.evaluate("() => { window.scrollTo(0, 0); document.querySelectorAll('*')"
                                              ".forEach(e => { if (e.scrollTop) e.scrollTop = 0; }); }"))
        self.shoot("01b_full_page", url, at=None, sizes=[(390, 844)], full=True)
        self.app.result = {"outcome": "sent"}
        self.state(**{**send, "challenge": "c-send-a"})
        self.shoot("02_sending", url, sizes=[(1920, 1080)],
                   act=lambda pg: (pg.click('[data-acct="mfa_send"]'), pg.wait_for_timeout(600)))
        self.state(**{**send, "challenge": "c-send-b"})
        self.shoot("02_sending", url, sizes=[(390, 844)],
                   act=lambda pg: (pg.click('[data-acct="mfa_send"]'), pg.wait_for_timeout(600)))
        self.state(**code(resend_at=time.time() + 40))
        self.shoot("03_code_sent", url, sizes=[(1920, 1080), (1280, 800), (390, 844)],
                   act=lambda pg: pg.fill("#sq-code", "482913"))
        self.state(**code(last_error="wrong_code"))
        self.shoot("04_wrong_code", url)
        self.state(**send, last_error="expired")
        self.shoot("05_expired", url)
        self.state(state="finishing")
        self.shoot("06_finishing", url)  # inside the polling window: no reload note yet
        # The real polling window, shortened: account.js stops the spinner and reads Code sent again (U1).
        self.shoot("06b_finishing_after_poll", url, init="window.bdhAccountPollMs = 200; window.bdhAccountPollForMs = 800;",
                   act=lambda pg: pg.wait_for_selector("#account [data-acct-reload]", state="visible"))
        self.state(state="mfa_locked", retry_at=time.time() + 1800)
        self.shoot("07_locked", url)
        self.state(**send, last_error="daily_limit", retry_at=time.time() + 6 * 3600)
        self.shoot("08_daily_limit", url)
        self.state(**send, last_error="too_soon", retry_at=time.time() + 420)
        self.shoot("09_too_soon", url)
        # A code-stage resend answered too_soon: the resend waits for it (review R4).
        self.state(**code(last_error="too_soon", retry_at=time.time() + 420, resend_at=time.time() - 30))
        self.shoot("09b_resend_too_soon", url)
        # Send code got no answer; the connector moved to the code stage anyway (ux.md v5.6): the tap's answer.
        import requests

        self.app.fail = requests.Timeout("slow")
        for size in ((1920, 1080), (390, 844)):
            self.app.then = code(last_error="no_answer", resend_at=time.time() + 59)
            self.state(**{**send, "challenge": f"c-na-{size[0]}"})
            self.shoot("13f_send_no_answer", url, sizes=[size],
                       act=lambda pg: (pg.click('[data-acct="mfa_send"]'),
                                       pg.wait_for_selector("#sq-code", state="visible")))
        self.app.fail = self.app.then = None
        # The same state on a plain page load: no tap says which step GE didn't answer (placeholder, UX).
        self.state(**code(last_error="no_answer", resend_at=time.time() + 59))
        self.shoot("13g_no_answer_unknown_step", url, sizes=[(1920, 1080), (390, 844)])
        # ux.md v5.8: Send code got no answer and the connector kept no code form: "No code to enter yet", no
        # code box and no Sign in, only the resend counting down. The tap's answer, then a plain page load.
        self.app.fail = requests.Timeout("slow")
        for size in ((1920, 1080), (390, 844)):
            self.app.then = {**send, "challenge": f"c-nc-{size[0]}b", "last_error": "no_answer",
                             "resend_at": time.time() + 59}
            self.state(**{**send, "challenge": f"c-nc-{size[0]}"})
            self.shoot("13h_send_no_answer_no_code", url, sizes=[size],
                       act=lambda pg: (pg.click('[data-acct="mfa_send"]'),
                                       pg.wait_for_selector("text=No code to enter yet")))
        self.app.fail = self.app.then = None
        self.state(**send, last_error="no_answer", resend_at=time.time() + 59)
        self.shoot("13i_no_code_page_load", url, sizes=[(1920, 1080), (390, 844)])
        # ux.md v5.9: a wait over 10 min (the password gap) names the time on the disabled button.
        self.state(**send, last_error="no_answer", resend_at=time.time() + 900)
        self.shoot("13j_no_code_long_wait", url, sizes=[(390, 844)])
        self.state(**code(last_error="busy", retry_at=time.time() + 300))
        self.shoot("10_busy", url)
        self.state(**send, last_error="busy", retry_at=time.time() + 300)
        self.shoot("10b_busy_before_a_code", url)
        self.state(state="starting")
        self.shoot("10c_starting", url)
        self.state(**send, mfa_reason="signed_out")
        self.shoot("11_sign_in_again", url)
        terms = "https://www.geappliances.com/terms"  # stands in for the reviewed link the connector sends
        self.state(state="needs_terms", challenge="t1", purpose="terms", email="s\u2022\u2022\u2022@example.com",
                   terms_url=terms)
        with mock.patch.object(account, "GE_TERMS_LINKS", frozenset({terms})):
            self.shoot("12_terms", url)
        self.state(**code())
        # Through the tunnel: a proxy header, so not the home network; the hub's own address in bold.
        with mock.patch.dict(os.environ, {"HUB_LAN_URL": "http://192.168.10.216:8000"}):
            self.shoot("13_off_home_network", url, headers={"CF-Connecting-IP": "203.0.113.9"})
        # Per-button errors (known not sent) and a lost answer (may have gone out).
        self.app.fail = remote.RemoteError("no supervisor")
        self.state(**{**send, "challenge": "c-err-1"})
        self.shoot("13b_send_error", url, sizes=[(1920, 1080)],
                   act=lambda pg: (pg.click('[data-acct="mfa_send"]'), pg.wait_for_timeout(800)))
        self.state(**{**send, "challenge": "c-err-2"})
        self.shoot("13b_send_error", url, sizes=[(390, 844)],
                   act=lambda pg: (pg.click('[data-acct="mfa_send"]'), pg.wait_for_timeout(800)))
        for w, h in TWO:
            self.state(**code())
            self.shoot("13c_sign_in_error", url, sizes=[(w, h)],
                       act=lambda pg: (pg.fill("#sq-code", "482913"), pg.click('[data-acct="mfa_verify"]'),
                                       pg.wait_for_timeout(800)))
        lost = remote.RemoteError("supervisor: lost reply")
        lost.sent = True
        self.app.fail = lost
        for w, h in TWO:
            self.state(**code())
            self.shoot("13d_sign_in_no_answer", url, sizes=[(w, h)],
                       act=lambda pg: (pg.fill("#sq-code", "482913"), pg.click('[data-acct="mfa_verify"]'),
                                       pg.wait_for_timeout(800)))
        self.app.fail = None
        # A challenge this session already used (the connector still shows it): Refresh, no dead tap (R1).
        from .models import AccountChallenge

        from django.utils import timezone

        self.app.mint = False
        for w, h in TWO:
            self.state(**code())
            self.client.get(url)  # the same session as the browser's: its row for this challenge
            AccountChallenge.objects.update(consumed_at=timezone.now())
            self.shoot("13e_used_refresh", url, sizes=[(w, h)], act=lambda pg: pg.fill("#sq-code", "482913"))
        self.app.mint = True

        # Machines: signed out (in 01), none listening, one listening.
        self.register()
        self.state(**signed_in)
        self.shoot("14_machines_none_listening", url, at="#machines")
        p = ApplianceProposal.objects.get(local_id=SERIALS[0])
        connector_ops.connect(p.pk, self.admin,
                              account_check=(p.local_id, SERIALS, account.install_cred_rev(self.install)))
        self.shoot("15_signed_in_one_listening", url)
        self.shoot("16_machines_one_listening", url, at="#machines")
        self.shoot("17_when_done", url, at="#machines ~ .hst-card", sizes=[(1920, 1080), (1440, 900), (390, 844)])
        self.shoot("17b_full_page_signed_in", url, at=None, sizes=[(390, 844)], full=True)
        self.state(state="needs_mfa", mfa_stage="send", challenge="c-x", purpose="mfa", mfa_reason="signed_out")
        self.shoot("17c_machines_signed_out", url, at="#machines")

        # A leased wall screen: nothing of the account (A1).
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

    def popup(self, name, path, clock, cookie=True, sizes=((1920, 1080), (1280, 800)), **kw):
        # Forced with BDHAlerts.show: what the hub's alert socket hands alerts.js. Wall screens are >= 1280 px;
        # narrower windows never open the socket, so a phone gets no pop-up (B9).
        alert = {"app": "smarthq", "key": "done:A1", "title": "Laundry done",
                 "body": "BDL Left \u00b7 finished at 3:32\u00a0PM\u00a0MST",
                 "message": "The laundry cycle has completed.", "embed_url": "", "ttl": 15, **kw}

        def act(pg):
            pg.evaluate("a => window.BDHAlerts.show(a)", alert)
            pg.wait_for_selector(".hub-alert.on", state="visible")
            pg.wait_for_timeout(500)

        self.shoot(name, path, at=None, sizes=list(sizes), act=act, cookie=cookie, end_check=False, clock=clock)

    def test_popup_shots(self):
        fault = dict(tone="warn", key="fault:A1", title="Laundry stopped",
                     body="BDL Left \u00b7 stopped at 3:32\u00a0PM\u00a0MST",
                     message="The laundry cycle on BDL Left stopped with a fault. Check the machine's display.")
        self.popup("21_popup_done_day", "/", DAY)
        self.popup("22_popup_done_night", "/", NIGHT)
        self.popup("23_popup_fault_day", "/", DAY, **fault)
        self.popup("24_popup_fault_night", "/", NIGHT, **fault)
        self.popup("25_popup_done_guest", "/", DAY, cookie=False, sizes=((1920, 1080),))
        self.report()