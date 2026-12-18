"""Screenshots of the Home Assistant access screens (UX spec section 8) for UX review.

Skipped unless BDH_SHOTS=1: it needs Playwright and writes PNGs, so CI never runs it.
Every shot is also checked: nothing overflows its card, no boxes overlap, no word breaks
mid-word, scrolled to the end nothing sits under a fixed element (rule 41), and no
template text ({# {% {{) shows. Problems are printed as "SHOT PROBLEMS [...]" and
written to problems.json next to the shots.

Run on builder.mi in the Playwright image, from a hub checkout plus the bdh-sdk:

    docker run --rm --network bdhnet --ipc=host -v "$PWD":/w -w /w \
      -e DB_NAME=test_db -e DB_HOST=pg -e DB_USER=postgres -e DB_PASSWORD=postgres \
      -e BDH_SHOTS=1 -e BDH_SHOTS_OUT=/w/out/shots \
      mcr.microsoft.com/playwright/python:v1.49.0-noble sh -c '
        pip install -r requirements.txt && sh docker/install_apps.sh sunpeaks &&
        pip install "<bdh-sdk checkout>[ha,qr,runtime]" playwright==1.49.0 &&
        python3 manage.py test hub_settings.test_ha_access_shots --tag=shots -v 1'
"""
import datetime
import json
import os
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings, tag
from django.urls import reverse
from django.utils import timezone

from broker import catalog, ha_policy, services
from broker.models import AppInstall, HaPickState, HaSceneApproval, HaShadowCount, HaTargetUse
from broker.tests.test_ha_scope import FakeHA
from broker import supervisor as _sup
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version

from . import ha_access
from .models import HAInstance
from .test_ha_access_ui import fake_names
from .test_ha_choose_ui import COVERED

OUT = os.environ.get("BDH_SHOTS_OUT", "/w/out/shots")
SIZES = [(1920, 1080), (1680, 1050), (1440, 900), (1280, 800), (390, 844)]
TWO = [(1920, 1080), (390, 844)]
PHONE = [(390, 844)]
LEGACY = "ha.call:switch.turn_on"

OVERLAP = r"""
const els = [...document.querySelectorAll('.hst-note, .hst-row, .ha-line, .hst-card')].filter(e => {
  const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
  return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && !e.closest('.hst-dirty, [hidden]')
    && e.checkVisibility({contentVisibilityAuto: true, opacityProperty: true, visibilityProperty: true}); });
const out = [];
for (let i = 0; i < els.length; i++) for (let j = i + 1; j < els.length; j++) {
  const a = els[i], b = els[j];
  if (a.contains(b) || b.contains(a)) continue;
  const p = a.getBoundingClientRect(), q = b.getBoundingClientRect();
  const w = Math.min(p.right, q.right) - Math.max(p.left, q.left), h = Math.min(p.bottom, q.bottom) - Math.max(p.top, q.top);
  if (w > 2 && h > 2) out.push([a.className, b.className, Math.round(h), (a.innerText||'').slice(0,40), (b.innerText||'').slice(0,40)]);
}
return out;
"""
# Controls under a fixed element that doesn't contain them (the save bar over buttons, rule 41).
FIXED_COVER = """
const out = [];
document.querySelectorAll('a[href], button, .hst-tog, summary').forEach(el => {
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height || !el.checkVisibility()) return;
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  if (y < 62 || y > innerHeight - 1 || x < 0 || x > innerWidth) return;
  const top = document.elementFromPoint(x, y);
  if (!top || el.contains(top) || top.contains(el)) return;
  for (let p = top; p && p !== document.body; p = p.parentElement) {
    if (getComputedStyle(p).position === 'fixed' && !p.contains(el)) {
      out.push((el.textContent || el.className).trim().slice(0, 30) + ' under ' + (p.id || p.className)); return; }
  }
});
return out;
"""
TO_END = """
window.scrollTo(0, document.documentElement.scrollHeight);
document.querySelectorAll('*').forEach(el => {
  const o = getComputedStyle(el).overflowY;
  if ((o === 'auto' || o === 'scroll') && el.scrollHeight > el.clientHeight) el.scrollTop = el.scrollHeight;
});
"""
OVERFLOW = """
const bad = [];
document.querySelectorAll('.hst-card, .hst-row, .ha-line, .hc-row, .hm-app').forEach(c => {
  const cr = c.getBoundingClientRect();
  c.querySelectorAll('*').forEach(e => {
    const r = e.getBoundingClientRect();
    if (r.width && r.right > cr.right + 1 && getComputedStyle(e).position !== 'fixed') bad.push((e.className||e.tagName) + ' ' + Math.round(r.right) + '>' + Math.round(cr.right));
  });
});
return [document.documentElement.scrollWidth > innerWidth, bad.slice(0, 8)];
"""
# List rows (UX): a dot never ends a line; each flag sits on its own line under the
# details, 2-4 px apart, lined up with the name; every warning flag has the one icon;
# status and chevron stay vertically centred in the row.
ROW_LINES = r"""
const out = [];
const top = (n, i) => { const r = document.createRange(); r.setStart(n, i); r.setEnd(n, i + 1);
  const b = r.getClientRects(); return b.length ? b[0].top : null; };
for (const row of document.querySelectorAll('.ap-item')) {
  const go = row.querySelector('.ap-go'); if (!go) continue;
  const name = go.querySelector('b'), det = go.querySelector('small:not(.ap-flags)');
  // The visible copy: in the link (wide), or the full-width line under the row (phone).
  const flags = [...row.querySelectorAll('.ap-flags')].find(f => f.getBoundingClientRect().width > 1);
  const label = name ? name.textContent.trim() : '?';
  const w = document.createTreeWalker(go, NodeFilter.SHOW_TEXT), chars = [];
  for (let n; (n = w.nextNode());) for (let i = 0; i < n.data.length; i++) chars.push([n, i]);
  chars.forEach(([n, i], k) => {
    if (n.data[i] !== '\u00b7' || top(n, i) === null) return;
    let j = k + 1;
    while (j < chars.length && (/\s/.test(chars[j][0].data[chars[j][1]]) || top(...chars[j]) === null)) j++;
    if (j >= chars.length) out.push([label, 'dot ends the row']);
    else if (Math.abs(top(n, i) - top(...chars[j])) > 2) out.push([label, 'dot ends a line']);
  });
  if (flags) {
    const nb = name.getBoundingClientRect(), ds = getComputedStyle(det);
    let prev = det.getBoundingClientRect().bottom, note = false;
    for (const f of flags.children) {
      const b = f.getBoundingClientRect(), t = f.textContent.trim();
      if (b.top < prev) out.push([label, 'flag shares a line', t]);
      else if (b.top - prev < 2 || b.top - prev > 4) out.push([label, 'flag gap ' + (b.top - prev).toFixed(1), t]);
      if (Math.abs(b.left - nb.left) > 1) out.push([label, 'flag not lined up with the name', t]);
      const warn = f.matches('.ap-check, .warn'), icons = f.querySelectorAll('i');
      if (warn && (icons.length !== 1 || !icons[0].matches('.fa-triangle-exclamation[aria-hidden="true"]'))) out.push([label, 'flag icon', t]);
      if (t.includes('\u26a0')) out.push([label, 'text warning sign', t]);
      // Severity order: warnings, then muted notes in the details line's grey and weight, no icon.
      if (warn && note) out.push([label, 'warning below a note', t]);
      if (!warn) {
        note = true;
        const cs = getComputedStyle(f);
        if (cs.color !== ds.color || cs.fontWeight !== ds.fontWeight) out.push([label, 'note not styled like the details', t]);
        if (icons.length) out.push([label, 'note has an icon', t]);
      }
      // Hanging indent: every line of the text starts at the text's left edge, right of the icon.
      const ft = f.querySelector('.ap-ft');
      if (!ft) out.push([label, 'flag text not in its own block', t]);
      else {
        const r = document.createRange(); r.selectNodeContents(ft);
        const fl = ft.getBoundingClientRect().left;
        const lines = [...r.getClientRects()].filter(x => x.width > 0);
        if (lines.some(x => Math.abs(x.left - fl) > 1)) out.push([label, 'wrapped flag line not under its text', t]);
        if (new Set(lines.map(x => Math.round(x.top))).size > 2) out.push([label, 'flag over two lines', t]);
        if (icons.length) {
          const ib = icons[0].getBoundingClientRect();
          if (ib.right > fl + 0.5) out.push([label, 'flag text overlaps its icon', t]);
          if (lines.length && (lines[0].top >= ib.bottom || lines[0].bottom <= ib.top)) out.push([label, 'flag text not beside its icon', t]);
        }
      }
      prev = b.bottom;
    }
  }
  // Centred in the row, or in its first line when the flags have a line of their own.
  const out1 = flags && flags.matches('.ap-flags-out');
  const rb = (out1 ? go : row).getBoundingClientRect(), mid = rb.top + rb.height / 2;
  for (const s of ['.ap-st', '.go']) {
    const e = row.querySelector(s); if (!e) continue;
    const b = e.getBoundingClientRect();
    if (b.height && Math.abs(b.top + b.height / 2 - mid) > 2) out.push([label, s + ' not centred']);
  }
}
return out;
"""


def ver(v, *perms, app="hello", **kw):
    return version(v, permissions=["alerts", *perms], **kw)


# Scroll the anchor into view, then back by the fixed header's height on whatever
# actually scrolls (the layout scrolls an inner element, not the window).
ANCHOR_JS = """(sel) => {
    const el = document.querySelector(sel);
    el.scrollIntoView();
    let p = el.parentElement;
    while (p && !(p.scrollHeight > p.clientHeight && /(auto|scroll)/.test(getComputedStyle(p).overflowY))) p = p.parentElement;
    (p || document.scrollingElement).scrollBy(0, -88);
}"""


@skipUnless(os.environ.get("BDH_SHOTS") == "1", "screenshots: set BDH_SHOTS=1 (needs Playwright)")
@tag("shots")
@override_settings(**SUPERVISOR)
class Shots(SupervisorMixin, CatalogTestCase, StaticLiveServerTestCase):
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
        t = self.names.things
        for eid, name, room, extra in (
                ("climate.living_room", "Living Room Floor", "Living room", {}),
                ("input_boolean.vacation_mode", "Vacation Mode", "", {}),
                ("switch.eco_dhw", "Hot Water Eco", "Mechanical", {}),
                ("cover.patio_door", "Patio Door", "Deck", {"device_class": "door"}),
                ("light.patio", "Patio Lights", "Deck", {})):
            t[eid] = {"id": eid, "name": name, "room": room, "device_id": "", "device_class": extra.get("device_class", ""),
                      "domain": eid.split(".", 1)[0], "found": True}
        self.names.phones["notify.mobile_app_gill"] = "Gill's Pixel"
        self.ha = FakeHA()
        for eid in t:
            self.ha.add(eid)
        self.ha.add("scene.movie", entity_id=["light.kitchen", "switch.living_room_tv_socket_1"])
        self.ha.add("scene.dinner", entity_id=["light.kitchen", "light.hall"])
        self.ha.add("scene.party")  # no member list
        for name in ("get_entity_state", "get_entity_states", "ws_commands", "post_service", "call_service"):
            p = mock.patch(f"bdh_sdk.ha.{name}", getattr(self.ha, name))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch("hub_settings.ha_access._load_names", lambda inst: self.names)
        p.start()
        self.addCleanup(p.stop)
        ha_access.forget_names()
        self.addCleanup(ha_access.forget_names)
        HAInstance.objects.get_or_create(id="ha", defaults={"name": "Home", "url": "http://ha.test:8123"})
        # Sun Peaks' zone, as its hub is set (the tz note must name it, not UTC).
        from .models import AppSetting
        AppSetting.objects.update_or_create(app_id="hub", key="location", defaults={"value": {
            "latitude": 50.88, "longitude": -119.9, "timezone": "America/Phoenix", "tz_auto": False}})
        get_user_model().objects.create_user("stefan", password="pw", is_staff=True, is_superuser=True)
        self.client.login(username="stefan", password="pw")
        os.makedirs(OUT, exist_ok=True)
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        self.addCleanup(self.pw.stop)
        self.browser = self.pw.chromium.launch()
        self.addCleanup(self.browser.close)
        self.problems = []

    def publish(self, *versions):
        self.served = catalog_data(*versions)
        catalog.refresh(force=True)

    def page(self, w, h):
        ctx = self.browser.new_context(viewport={"width": w, "height": h})
        ctx.add_cookies([{"name": "sessionid", "value": self.client.cookies["sessionid"].value,
                          "url": self.live_server_url}])
        return ctx.new_page()

    def shoot(self, name, path, sizes=TWO, act=None, full=True, anchor=None):
        for w, h in sizes:
            pg = self.page(w, h)
            pg.goto(self.live_server_url + path)
            pg.wait_for_load_state("networkidle")
            # full-page capture grows the viewport, which brings the parked (off) save bar into frame
            pg.add_style_tag(content=".hst-dirty:not(.on){display:none!important}")
            if act:
                act(pg)
                pg.wait_for_timeout(400)  # let transitions (fold chevrons) finish
            if anchor:
                # clear of the fixed header, so the anchored heading or note shows (#584 shots)
                pg.evaluate(ANCHOR_JS, anchor)
            over = pg.evaluate("() => {" + OVERFLOW + "}")
            if over[0] or over[1]:
                self.problems.append((name, w, over))
            overlap = pg.evaluate("() => {" + OVERLAP + "}")
            if overlap:
                self.problems.append((name, w, "overlap", overlap[:5]))
            covered = pg.evaluate("() => {" + COVERED + "}")
            if covered:
                self.problems.append((name, w, "covered", covered[:5]))
            # scrolled to the end, the last control clears the save bar (rule 41)
            fixed = pg.evaluate("() => {" + TO_END + FIXED_COVER + "}")
            if fixed:
                self.problems.append((name, w, "under fixed at end", fixed[:5]))
            leaked = pg.evaluate("() => { const t = document.body.innerText; return ['{#', '#}', '{%', '%}', '{{', '}}'].filter(x => t.includes(x)); }")
            if leaked:
                self.problems.append((name, w, "template text", leaked))
            rows = pg.evaluate("() => {" + ROW_LINES + "}")
            if rows:
                self.problems.append((name, w, "list row", rows[:8]))
            if anchor:
                pg.evaluate(ANCHOR_JS, anchor)
            if full and not anchor:
                # the layout scrolls an inner element, so page through it with viewport shots
                info = pg.evaluate("""() => {
                    let best = document.scrollingElement, most = best.scrollHeight - best.clientHeight;
                    for (const el of document.querySelectorAll('*')) {
                        const o = getComputedStyle(el).overflowY;
                        if ((o === 'auto' || o === 'scroll') && el.scrollHeight - el.clientHeight > most) {
                            best = el; most = el.scrollHeight - el.clientHeight; }
                    }
                    window.__sc = best; best.scrollTop = 0;
                    return [most, best.clientHeight];
                }""")
                most, view = info
                step = max(200, view - 120)
                top, n = 0, 1
                while True:
                    pg.evaluate(f"window.__sc.scrollTop = {top}")
                    pg.wait_for_timeout(150)
                    pg.screenshot(path=f"{OUT}/{name}_{w}{'' if n == 1 else f'_p{n}'}.png", full_page=False)
                    if top >= most or n >= 8:
                        break
                    top, n = min(top + step, most), n + 1
                pg.context.close()
                continue
            pg.screenshot(path=f"{OUT}/{name}_{w}.png", full_page=False)
            pg.context.close()

    def settle(self):
        # the new container's first RPC presents its token, then the supervisor shows it running
        from broker import tokens as _tok
        rec = AppInstall.objects.get()
        if not rec.pending_access:
            return
        _tok.confirm_token(rec, rec.pending_access["generation"], presented=True)
        services.settle_ha_access(AppInstall.objects.get(), _sup.get_app("hello"))
        assert not AppInstall.objects.get().pending_access, "settle did not promote"

    def manage(self):
        return reverse("hub_settings_app_manage", args=["hello"])

    def reset(self):
        AppInstall.objects.all().delete()
        HaPickState.objects.all().delete()
        HaSceneApproval.objects.all().delete()
        HaTargetUse.objects.all().delete()
        HaShadowCount.objects.all().delete()
        ha_policy._store_mode("log")
        ha_policy.set_legacy_accept(True)

    def use(self, eid, *, refuse="", ago=1, svc="turn_on", n=3):
        dom = eid.split(".", 1)[0]
        HaTargetUse.objects.update_or_create(
            app_id="hello", instance="ha", domain=dom, service=svc, target=eid,
            would_refuse=bool(refuse), reason=refuse, policy_version=1,
            defaults=dict(first_seen=timezone.now() - datetime.timedelta(days=ago, hours=2),
                          last_seen=timezone.now() - datetime.timedelta(hours=ago * 3), count=n))

    def test_apps_row_with_talks_to(self):
        # The Apps list row with both markers: "Check what it talks to" (the connection report) and
        # the Home Assistant flag, unlimited (amber) and limited.
        marks = mock.patch("hub_settings.apps_views._connection_marks", lambda: ({"hello"}, False))
        marks.start()
        self.addCleanup(marks.stop)
        apps = reverse("hub_settings_apps")
        self.reset()
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        self.shoot("71_apps_list_check_and_unlimited", apps, PHONE)
        # The hanging indent is for the long amber Home Assistant flag; the short "Check what it
        # talks to" marker never wraps (egress test_apps_list_marker_and_note).
        self.wrap_probe(apps)
        self.reset()
        self.publish(ver("1.0.0", "ha.call:switch.turn_on@pick:switch.*", "ha.call:switch.turn_off@pick:switch.*"))
        services.install("hello")
        self.shoot("72_apps_list_check_and_limited", apps, PHONE)
        # A muted note ("Waiting for you": an update waits on the admin) below a warning.
        self.reset()
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        self.publish(ver("2.0.0", LEGACY + "@switch.eco_dhw"), ver("1.0.0", LEGACY))
        services.update_to("hello")
        self.shoot("73_apps_list_waiting_and_warning", apps, TWO)
        self.report("problems_apps_row.json")

    def wrap_probe(self, path):
        """The hanging indent, proved on flags squeezed so every one wraps: the text starts beside
        its icon and every wrapped line starts under the text. Controls, each caught by its own check:
        the old inline layout (icon, space, text), where a wrapped line runs back under the icon; and
        text that drops below its icon."""
        squeeze = ".ap-item .ap-flags > span { max-width: 110px; }"
        old_inline = (".ap-item .ap-flags > span { display: block !important; }"
                      ".ap-item .ap-flags .ap-ft { display: inline !important; }")  # the page's style sits later in the body
        space = "document.querySelectorAll('.ap-flags i').forEach(i => i.after(document.createTextNode(' ')))"
        wrapped = """() => [...document.querySelectorAll('.ap-flags .ap-ft')].filter(ft => {
            const r = document.createRange(); r.selectNodeContents(ft);
            return new Set([...r.getClientRects()].map(x => Math.round(x.top))).size > 1; }).length"""
        for name, css, js, want in (
                ("probe", squeeze, "", None),
                ("control_under_icon", squeeze + old_inline, space, "wrapped flag line not under its text"),
                ("control_below_icon", squeeze + ".ap-item .ap-flags > span { display: block !important; }", "",
                 "flag text not beside its icon")):
            pg = self.page(390, 844)
            pg.goto(self.live_server_url + path)
            pg.wait_for_load_state("networkidle")
            pg.add_style_tag(content=css)
            if js:
                pg.evaluate(js)
            pg.evaluate("document.querySelector('.ap-flags').scrollIntoView({block: 'center'})")
            n = pg.evaluate(wrapped)
            found = {r[1] for r in pg.evaluate("() => {" + ROW_LINES + "}")} & {
                "wrapped flag line not under its text", "flag text not beside its icon"}
            pg.screenshot(path=f"{OUT}/71_wrap_{name}_390.png", full_page=False)
            pg.context.close()
            if not n:
                self.problems.append(("wrap " + name, "no flag wrapped"))
            elif want is None and found:
                self.problems.append(("wrap " + name, sorted(found)))
            elif want is not None and want not in found:
                self.problems.append(("wrap " + name, "control not caught", sorted(found)))

    def test_shots(self):
        m = self.manage()
        # 1 frame: nothing chosen
        self.reset()
        self.publish(ver("1.0.0", "ha.call:switch.turn_on@pick:switch.*", "ha.call:switch.turn_off@pick:switch.*"))
        services.install("hello")
        self.shoot("01_manage_frame_none", m, SIZES, anchor="#ha")
        line = next(ln for ln in ha_access.card(AppInstall.objects.get())["desc"]["lines"] if ln["kind"] == "chosen")
        choose = line["url"]
        self.shoot("10_choose_all", choose, SIZES, full=False)
        self.shoot("11_choose_search_heater", choose, act=lambda p: (p.fill("#hc-q", "heater"), p.wait_for_timeout(300)), full=False)
        self.shoot("12_choose_search_empty", choose, act=lambda p: (p.fill("#hc-q", "zzzz"), p.wait_for_timeout(300)), full=False)

        def add_heater(p):
            p.fill("#hc-q", "heater")
            p.wait_for_timeout(200)
            p.locator("input[name=pick][value='switch.patio_heater']").check(force=True)
            p.wait_for_timeout(300)
        self.shoot("13_choose_savebar_outdoor_heat", choose, act=add_heater, full=False)
        # wall keyboard: a 1920x540 viewport stands in for the on-screen keyboard
        self.shoot("14_choose_wall_keyboard", choose, [(1920, 540)],
                   act=lambda p: (p.focus("#hc-q"), p.fill("#hc-q", "socket")), full=False)
        self.client.post(choose, {"pick": ["switch.living_room_tv_socket_1", "switch.office_tv_socket_1",
                                           "switch.patio_heater"]})
        self.shoot("15_choose_saved_chosen", choose, full=False)
        def fail_save(p):
            p.click("[data-show=all]")
            p.fill("#hc-q", "Loose Plug 1")
            p.locator("input[value='switch.loose_1']").check(force=True)
            with p.expect_navigation():
                p.locator("#hst-dirty [data-act=save]").click()  # the bar: the in-page Save hides under it
        with mock.patch("broker.services.save_ha_picks", side_effect=services.ServiceError("x")):
            self.shoot("16_choose_failed", choose, act=fail_save, full=False)
        # Home Assistant silent: the saved list shows, nothing can be changed
        ok_names = self.names
        self.names = ha_access.Names(False, {}, {})
        ha_access.forget_names()
        self.shoot("17_choose_ha_silent", choose, SIZES, full=False)
        self.names = ok_names
        ha_access.forget_names()

        def silent_save(p):
            p.click("[data-show=all]")
            p.fill("#hc-q", "Loose Plug 1")
            p.locator("input[value='switch.loose_1']").check(force=True)
            self.names = ha_access.Names(False, {}, {})  # HA stops answering before Save
            ha_access.forget_names()
            with p.expect_navigation():
                p.locator("#hst-dirty [data-act=save]").click()  # the bar: the in-page Save hides under it
        for size in TWO:  # each size renders with HA answering; the act silences it
            self.names = ok_names
            ha_access.forget_names()
            self.shoot("18_choose_save_ha_silent", choose, [size], act=silent_save, full=False)
        self.names = ok_names
        ha_access.forget_names()
        self.shoot("02_manage_frame_chosen", m, anchor="#ha")

        # 2 device_control-like: legacy -> pick update, seeded with one missing, blocked rows
        self.reset()
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        for e in ("switch.room_01_socket_1", "switch.patio_heater", "switch.room_03_socket_7"):
            self.use(e)
        self.shoot("20_manage_unlimited_no_update", m)
        self.publish(ver("2.0.0", "ha.call:switch.turn_on@pick:switch.*", "ha.call:switch.turn_off@pick:switch.*",
                         "ha.call:scene.turn_on@approve:scene"), ver("1.0.0", LEGACY))
        self.shoot("21_manage_unlimited_with_update", m)
        self.shoot("30_update_review", m, anchor="#review")
        services.update_to("hello", approve=True)
        self.shoot("45_waiting_for_start", m, full=False)
        self.settle()
        rec = AppInstall.objects.get()
        HaPickState.objects.update_or_create(install=rec, instance="ha", cap="pick:switch.*", defaults={
            "proposed": ["switch.room_01_socket_1", "switch.patio_heater", "switch.room_03_socket_7"],
            "missing": ["switch.old_garage_plug"], "seeded_from": "usage"})
        HaPickState.objects.update_or_create(install=rec, instance="ha", cap="approve:scene", defaults={
            "proposed": ["scene.movie", "scene.party"], "missing": [], "seeded_from": "usage"})
        self.shoot("40_waiting_device_control_seeded", m, SIZES)
        # save, then change a scene
        # the form posts the reach it showed with each scene (scene_hash)
        r = self.client.post(reverse("hub_settings_app_ha_access", args=["hello"]),
                             {"scene": ["ha|scene.movie"],
                              "scene_hash": [f"ha|scene.movie={ha_policy.scene_reach('ha', 'scene.movie')[1]}"]},
                             follow=True)
        assert "Saved." in r.content.decode(), "41 save failed"
        self.ha.add("scene.movie", entity_id=["light.kitchen", "switch.patio_heater"])
        self.use("switch.loose_9", refuse="not_listed", ago=1)
        self.use("switch.patio_heater", refuse="", ago=0)
        self.use("light.patio", refuse="out_of_scope", ago=2, n=1)
        self.shoot("41_scene_changed_and_blocked", m,
                   act=lambda p: p.evaluate("document.querySelectorAll('#ha details').forEach(d => d.open = true)"))

        # 3 vacation_mode-like fixed lists (heating, helper, outside), log-mode findings
        self.reset()
        perms = ["ha.call:switch.turn_on@switch.patio_heater", "ha.call:switch.turn_off@switch.patio_heater",
                 "ha.call:switch.turn_on@switch.eco_dhw", "ha.call:switch.turn_off@switch.eco_dhw",
                 "ha.call:climate.set_temperature@climate.living_room",
                 "ha.call:input_boolean.turn_on@input_boolean.vacation_mode",
                 "ha.call:input_boolean.turn_off@input_boolean.vacation_mode",
                 "ha.call:cover.open_cover@cover.patio_door"]
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        self.publish(ver("2.0.0", *perms), ver("1.0.0", LEGACY))
        self.shoot("31_install_like_review_vacation", m, anchor="#review")
        services.update_to("hello", approve=True)
        self.settle()
        self.shoot("42_waiting_fixed_list", m, SIZES)
        r = self.client.post(reverse("hub_settings_app_ha_access", args=["hello"]),
                             {"line": [ln["id"] for ln in ha_access.card(AppInstall.objects.get())["desc"]["all"]]}, follow=True)
        assert "Saved." in r.content.decode(), "43 save failed"
        self.shoot("43_vacation_limited", m)

        # 3b a line granted in part (mixed), a scene awaiting approval, a scene changed before Save
        self.reset()
        self.publish(ver("1.0.0", "ha.call:light.turn_on@light.kitchen", "ha.call:light.turn_off@light.kitchen",
                         "ha.call:light.turn_on@light.hall", "ha.call:scene.turn_on@scene.movie"))
        services.install("hello", permissions=["alerts", "ha.call:light.turn_on@light.kitchen",
                                               "ha.call:light.turn_on@light.hall",
                                               "ha.call:scene.turn_on@scene.movie"], scene_seen={})
        self.shoot("47_mixed_line_and_scene_awaiting", m, TWO, anchor="#ha")
        assert 'aria-checked="mixed"' in self.client.get(m).content.decode(), "47 mixed"
        self.reset()
        self.publish(ver("1.0.0", "ha.call:scene.turn_on@approve:scene"))
        services.install("hello")
        HaPickState.objects.update_or_create(install=AppInstall.objects.get(), instance="ha", cap="approve:scene",
                                             defaults={"proposed": ["scene.movie"], "confirmed_at": None})
        movie = list(self.ha.states["scene.movie"]["entity_id"])

        def change_then_save(p):
            # differs from what this page showed (each size renders the last change)
            now = self.ha.states["scene.movie"]["entity_id"]
            extra = "light.hall" if "light.hall" not in now else "light.patio"
            assert extra not in movie and sorted(set(movie + [extra])) != sorted(set(now)), "48 act changes nothing"
            self.ha.states["scene.movie"]["entity_id"] = movie + [extra]
            with p.expect_navigation():
                p.locator("#ha form .ha-foot [data-save]").click()
        self.shoot("48_scene_changed_before_save", m, TWO, act=change_then_save, anchor="#ha")
        assert not HaSceneApproval.objects.exists(), "48 approved a changed scene"
        self.ha.states["scene.movie"]["entity_id"] = movie

        # 4 sentinel phones
        self.reset()
        self.publish(ver("1.0.0", "ha.call:notify.*@pick:notify.*"))
        services.install("hello")
        self.shoot("44_sentinel_phones", m)

        # 5 rollback states
        self.reset()
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        self.publish(ver("2.0.0", "ha.call:switch.turn_on@pick:switch.*"), ver("1.0.0", LEGACY))
        services.update_to("hello", approve=True)
        self.settle()
        rec = AppInstall.objects.get()
        HaPickState.objects.update_or_create(install=rec, instance="ha", cap="pick:switch.*",
                                             defaults={"proposed": ["switch.loose_2"]})
        services.update_to("hello", "1.0.0", approve=True)
        self.settle()
        self.shoot("50_rollback_never_saved_log", m)
        self.reset()
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        self.publish(ver("2.0.0", "ha.call:switch.turn_on@pick:switch.*"), ver("1.0.0", LEGACY))
        services.update_to("hello", approve=True)
        self.settle()
        url = next(ln for ln in ha_access.card(AppInstall.objects.get())["desc"]["lines"] if ln["kind"] == "chosen")["url"]
        r = self.client.post(url, {"pick": ["switch.loose_2", "switch.patio_heater"]}, follow=True)
        assert "Saved." in r.content.decode(), "51 pick save failed"
        lines = [ln["id"] for ln in ha_access.card(AppInstall.objects.get())["desc"]["lines"] if ln.get("on", True)]
        self.client.post(reverse("hub_settings_app_ha_access", args=["hello"]), {"line": lines})
        services.update_to("hello", "1.0.0", approve=True)
        self.settle()
        self.shoot("51_rollback_saved_log", m)
        ha_policy._store_mode("enforce")
        self.shoot("52_rollback_limits_on", m)

        # 6 install screen + refusals
        self.reset()
        self.publish(ver("1.0.0", "ha.call:light.turn_on@light.kitchen", "ha.call:light.turn_off@light.kitchen",
                         "ha.call:switch.turn_on@pick:switch.*", "ha.call:scene.turn_on@scene.movie",
                         "ha.call:scene.turn_on@scene.party"))
        store = reverse("hub_settings_store_app", args=["hello"])
        self.shoot("60_install_limited", store, SIZES)
        ha_policy.set_legacy_accept(False)
        self.publish(ver("1.0.0", LEGACY))
        self.shoot("61_install_unlimited_refused", store)
        ha_policy.set_legacy_accept(True)
        self.publish(ver("1.0.0", "ha.call:switch.turn_on@pick:switch.*", min_hub=99))
        self.shoot("62_install_needs_newer_hub", store, TWO)
        # 7 Apps list + mode row
        self.reset()
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        self.shoot("70_apps_list_unlimited", reverse("hub_settings_apps"))
        ha = reverse("hub_settings_ha")
        HaShadowCount.objects.create(app_id="hello", day=ha_policy.today(), policy_version=1, kind="legacy",
                                     revision=ha_policy.revision(AppInstall.objects.get()), calls=1200, would_refuse=2)
        self.shoot("80_mode_not_ready", ha, SIZES, anchor="#ha-mode")
        counts = list(HaShadowCount.objects.values())
        HaShadowCount.objects.all().delete()
        for c in counts:
            c.pop("id", None)
            HaShadowCount.objects.create(**c)
        self.shoot("82_mode_off_rollback_open", ha, anchor="#ha-mode",
                   act=lambda p: p.evaluate("document.querySelectorAll('#ha-mode details').forEach(d => d.open = true)"))
        ha_policy._store_mode("off")
        self.shoot("83_apps_list_limits_off", reverse("hub_settings_apps"))
        self.shoot("84_mode_off", ha, anchor="#ha-mode")
        ha_policy._store_mode("log")
        real = ha_policy.gate

        def ready(day=None):
            g = real(day)
            return {**g, "ok": True, "problems": [],
                    "apps": [{**a, "legacy": False, "covered": True, "missing_paths": [], "calls": max(a["calls"], 1200)} for a in g["apps"]]}
        HaShadowCount.objects.update(would_refuse=0)
        with mock.patch("broker.ha_policy.gate", ready):
            self.shoot("85_mode_ready", ha, anchor="#ha-mode")
        # 81: a limited app with no calls in the window (UX: "an app that has no calls")
        self.reset()
        self.publish(ver("1.0.0", "ha.call:light.turn_on@light.kitchen"))
        services.install("hello")
        self.shoot("81_mode_block_anyway", ha, anchor="#ha-mode")
        assert "Block anyway" in self.client.get(ha).content.decode(), "81 block anyway"
        self.client.post(reverse("hub_settings_ha_mode"), {"op": "waive", "app": "hello"})
        self.shoot("81_mode_after_block_anyway", ha, anchor="#ha-mode")
        after = self.client.get(ha).content.decode()
        assert "Counted as ready by stefan, Today," in after and "hm-mark ok" in after and ">Undo<" in after, "81 waive"
        self.reset()
        dc = "device_control"
        with override_settings(HUB_SITE="mercerisland"):
            self.served = catalog_data(ver("1.0.0", "ha.call:switch.turn_on@pick:switch.*",
                                           "ha.call:switch.turn_off@pick:switch.*"), app_id=dc)
            catalog.refresh(force=True)
            services.install(dc)
            rec = AppInstall.objects.get(app_id=dc)
            assert not any(s.proposed for s in HaPickState.objects.filter(install=rec)), "MI got seeds"
            self.shoot("46_mi_install_no_seeds", reverse("hub_settings_app_manage", args=[dc]), anchor="#ha")
        self.report()

    def test_off_hold(self):
        # Settings -> Home Assistant -> "Turn off all limits": the fold open with the hold idle, the
        # hold mid-fill, "Not turned off" (the session expired: the post lands on the sign-in page),
        # and the page after Off with its banner.
        self.reset()
        self.publish(ver("1.0.0", LEGACY))
        services.install("hello")
        ha = reverse("hub_settings_ha")
        for w, h in ((1920, 1080), (1280, 800), (390, 844)):
            ha_policy._store_mode("log")
            pg = self.page(w, h)
            pg.goto(self.live_server_url + ha)
            pg.wait_for_load_state("networkidle")
            pg.add_style_tag(content=".hst-dirty:not(.on){display:none!important}")
            pg.click("#hm-off summary")
            pg.wait_for_timeout(400)
            pg.evaluate("document.getElementById('hm-off').scrollIntoView({block: 'center'})")
            pg.wait_for_selector("#hm-off-btn[data-hold='idle']")
            over = pg.evaluate("() => {" + OVERFLOW + "}")
            if over[0] or over[1]:
                self.problems.append(("90_off", w, over))
            pg.screenshot(path=f"{OUT}/90_off_fold_open_{w}.png")
            box = pg.locator("#hm-off-btn").bounding_box()
            x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            pg.mouse.move(x, y)
            pg.mouse.down()
            pg.wait_for_timeout(650)
            pg.screenshot(path=f"{OUT}/91_off_mid_fill_{w}.png")
            pg.mouse.move(x, y - 400)  # off the button: cancelled
            pg.mouse.up()
            pg.wait_for_selector("#hm-off-btn[data-hold='idle']", timeout=8000)
            # Signed out while the page was open.
            pg.context.clear_cookies()
            pg.mouse.move(x, y)
            pg.mouse.down()
            pg.wait_for_selector("#hm-off-btn[data-hold='err']", timeout=8000)
            pg.mouse.up()
            pg.wait_for_timeout(300)
            assert "Not turned off" in pg.inner_text("#hm-off-btn"), pg.inner_text("#hm-off-btn")
            assert "Sign in again." in pg.inner_text("#hm-off-btn"), pg.inner_text("#hm-off-btn")
            assert ha_policy.mode() == "log", "92: a signed-out hold turned limits off"
            pg.screenshot(path=f"{OUT}/92_off_not_turned_off_{w}.png")
            pg.context.close()
            # And the real thing.
            pg = self.page(w, h)
            pg.goto(self.live_server_url + ha)
            pg.wait_for_load_state("networkidle")
            pg.add_style_tag(content=".hst-dirty:not(.on){display:none!important}")
            pg.click("#hm-off summary")
            pg.wait_for_timeout(400)
            pg.evaluate("document.getElementById('hm-off').scrollIntoView({block: 'center'})")
            box = pg.locator("#hm-off-btn").bounding_box()
            pg.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            with pg.expect_navigation(timeout=15000):
                pg.mouse.down()
                pg.wait_for_selector("#hm-off-btn[data-hold='ok']", timeout=8000)
                pg.mouse.up()
            pg.wait_for_load_state("networkidle")
            assert ha_policy.mode() == "off", "93: the hold didn't turn limits off"
            pg.add_style_tag(content=".hst-dirty:not(.on){display:none!important}")
            pg.evaluate("document.getElementById('ha-mode').scrollIntoView()")
            pg.wait_for_timeout(200)
            card = pg.inner_text("#ha-mode")
            assert "Saved." not in card, "93: a green Saved. next to the Off banner"
            assert "Block can be chosen after Allow has recorded what apps do." in card, "93: Block greyed with no reason"
            pg.screenshot(path=f"{OUT}/93_off_after_banner_{w}.png")
            pg.context.close()
        ha_policy._store_mode("log")
        self.report("problems_off.json")

    def test_dropped_by_the_hub(self):
        # #584: the hub turned the access off itself (a build it hadn't approved runs). Written so it
        # runs on main too: there the same state shows no note (the "before" shots). Then the way
        # back (UX): unlimited through Permissions (Change, the switch, Save), limited through the
        # card (a control on, Save), each shot open and after saving, at both widths.
        apps = reverse("hub_settings_apps")
        perms_fold = "details:has(> form[action$='/permissions/'])"

        def dropped(perm):
            self.reset()
            self.sup.image_for = lambda app_id, v: version(v)["image"]
            self.sup.catalog_image_for = lambda app_id, v: version(v)["image"]
            _sup.forget_views()
            self.publish(ver("1.0.0", perm))
            services.install("hello")
            foreign = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "f" * 64
            self.sup.image_for = lambda app_id, v: foreign
            self.sup.catalog_image_for = lambda app_id, v: "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "e" * 64
            _sup.forget_views()
            services.reconcile_all()
            assert not ha_policy.current_grants(AppInstall.objects.get()), "the foreign build kept its access"

        def open_switch(p):
            p.click(f"{perms_fold} > summary")
            p.locator(f"{perms_fold} input[name=perm][value='{LEGACY}']").check(force=True)

        def switch_save(p):
            open_switch(p)
            with p.expect_navigation():
                p.locator(f"{perms_fold} [data-save]").click()

        def card_on(p):
            p.locator("#ha form input[name=line]").first.check(force=True)

        def card_save(p):
            card_on(p)
            with p.expect_navigation():
                p.locator("#ha form .ha-foot [data-save]").click()

        for perm, tag, open_, save in ((LEGACY, "unlimited", open_switch, switch_save),
                                       ("ha.call:switch.turn_on@switch.eco_dhw", "limited", card_on, card_save)):
            dropped(perm)
            self.shoot(f"95_dropped_{tag}_manage", self.manage(), TWO, anchor="#ha")
            self.shoot(f"95_dropped_{tag}_apps", apps, TWO, full=False)
            self.shoot(f"96_dropped_{tag}_turning_on", self.manage(), TWO, act=open_,
                       anchor=perms_fold if tag == "unlimited" else "#ha")
            for size in TWO:  # each width saves from the dropped state
                dropped(perm)
                self.shoot(f"97_dropped_{tag}_saved", self.manage(), [size], act=save,
                           anchor=".hst-note.ok[role=status], #ha")  # the saved note when there is one
                print("SAVED", tag, size, ha_policy.current_grants(AppInstall.objects.get()))
            self.shoot(f"97_dropped_{tag}_saved_apps", apps, TWO, full=False)
        # This version asks for other unlimited access than what was turned off: nothing to restore.
        dropped(LEGACY)
        AppInstall.objects.update(requested_permissions=["alerts", "ha.call:light.turn_on"])
        self.shoot("98_dropped_unlimited_other_ask_manage", self.manage(), TWO, anchor="#ha")
        # Paused: a build the hub can't verify yet (its catalog copy can't speak for it), still
        # paused after the next check: the neutral note on Manage, the muted flag on the Apps list.
        for perm, tag in ((LEGACY, "unlimited"), ("ha.call:switch.turn_on@switch.eco_dhw", "limited")):
            self.reset()
            self.sup.image_for = self.sup.catalog_image_for = lambda app_id, v: version(v)["image"]
            _sup.forget_views()
            self.publish(ver("1.0.0", perm))
            services.install("hello")
            unseen = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "d" * 64
            self.sup.image_for = self.sup.catalog_image_for = lambda app_id, v: unseen
            _sup.forget_views()
            with mock.patch("broker.catalog.confirmed_age", lambda: float("inf")):
                services.reconcile_all()
                services.reconcile_all()
            record = AppInstall.objects.get()
            assert ha_policy.current_grants(record) and record.ha_paused["checks"] >= 1, record.ha_paused
            self.shoot(f"99_paused_{tag}_manage", self.manage(), TWO, anchor="#ha")
            self.shoot(f"99_paused_{tag}_apps", apps, TWO, full=False)
        self.report("problems_dropped.json")

    def report(self, name="problems.json"):
        with open(f"{OUT}/{name}", "w") as f:
            json.dump(self.problems, f, indent=1)
        print("SHOT PROBLEMS", json.dumps(self.problems))
