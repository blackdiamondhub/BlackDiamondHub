"""Save paths of the Home Assistant screens (review of the UX round): what a
Save writes is what the admin was shown, never more.

1. A grouped line granted in part shows as mixed and keeps its exact part.
2. A scene is approved only with the reach the admin saw (Manage).
3. The install screen binds its scenes the same way.
4. Choose saves nothing it can't check against Home Assistant."""
import ast
import datetime
import html
import itertools
import math
import pathlib
import re
import time
from html.parser import HTMLParser
from unittest import mock
from zoneinfo import ZoneInfo

from django.urls import reverse

from broker import ha_policy, services
from broker.models import HaPickState, HaSceneApproval, HaTargetPick
from broker.tests.test_ha_access import HALL, KITCHEN, v
from broker.tests.test_ha_review import CallMixin
from broker.tokens import token_for

from . import ha_access, ha_access_views
from .test_ha_access_ui import SCENE, SWITCH_PICK, HaScreens

KOFF = "ha.call:light.turn_off@light.kitchen"
MOVIE = "ha.call:scene.turn_on@scene.movie"


class _Form(HTMLParser):
    """The inputs of one form as a browser sees them."""

    def __init__(self, action):
        super().__init__()
        self.action, self.inside, self.inputs = action, False, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.inside = a.get("action") == self.action
        elif tag == "input" and self.inside:
            self.inputs.append(a)

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


def browser_post(page, action, toggle=()):
    """What a browser posts from ``page``'s form at ``action`` after the admin
    taps each checkbox value in ``toggle`` once (in order). A tap on a mixed
    box behaves like _ha_card.html's script: it turns the box on and stops
    its "keep"."""
    f = _Form(action)
    f.feed(page)
    boxes = [i for i in f.inputs if i.get("type") == "checkbox"]
    state = {(b["name"], b["value"]): "checked" in b and "disabled" not in b for b in boxes}
    stopped = set()
    for value in toggle:
        box = next(b for b in boxes if b["value"] == value)
        key = (box["name"], box["value"])
        state[key] = not state[key]
        if "data-mixed" in box:
            stopped.add(value)
    data = {}
    for i in f.inputs:
        if "disabled" in i:
            continue
        if i.get("type") == "hidden":
            if i.get("name") == "keep" and i.get("value") in stopped:
                continue
            data.setdefault(i["name"], []).append(i.get("value", ""))
    for (name, value), on in state.items():
        if on:
            data.setdefault(name, []).append(value)
    return data


class Base(CallMixin, HaScreens):
    def save_url(self):
        return reverse("hub_settings_app_ha_access", args=["hello"])

    def save(self, page=None, toggle=()):
        page = page or self.manage()
        return self.client.post(self.save_url(), browser_post(page, self.save_url(), toggle), follow=True)

    def granted_calls(self):
        return sorted(p for p in self.record().granted_permissions if p.startswith("ha.call:"))


# --- 1. grouped lines granted in part ---------------------------------------------

class MixedLineTests(Base):
    def setUp(self):
        super().setUp()
        self.publish(v("1.0.0", KITCHEN, KOFF, HALL))

    def install(self, granted):
        services.install("hello", permissions=["alerts", *granted])

    def kitchen(self):
        return next(ln for ln in self.card()["desc"]["lines"] if KITCHEN in ln["perms"])

    def test_a_line_granted_in_part_renders_mixed_not_on(self):
        self.install([KITCHEN, HALL])
        ln = self.kitchen()
        self.assertEqual((ln["on"], ln["mixed"], ln["granted"]), (False, True, [KITCHEN]))
        page = self.manage()
        box = re.search(rf'<input type="checkbox" name="line" value="{ln["id"]}"[^>]*>', page).group(0)
        self.assertNotIn("checked", box.replace('aria-checked="mixed"', ""))
        self.assertIn('data-mixed aria-checked="mixed"', box)
        self.assertIn(f'name="keep" value="{ln["id"]}"', page)
        self.assertIn("Some of these are allowed. Turn it on to allow all of them.", page)

    def test_an_unrelated_edit_keeps_the_mixed_lines_exact_part(self):
        self.install([KITCHEN, HALL])
        hall = next(ln for ln in self.card()["desc"]["lines"] if HALL in ln["perms"])
        self.save(toggle=[hall["id"]])  # the admin turns Hall off, nothing else
        self.assertEqual(self.granted_calls(), [KITCHEN])

    def test_ticking_a_mixed_line_grants_all_of_it(self):
        self.install([KITCHEN, HALL])
        self.save(toggle=[self.kitchen()["id"]])
        self.assertEqual(self.granted_calls(), sorted([HALL, KITCHEN, KOFF]))

    def test_unticking_a_mixed_line_revokes_all_of_it(self):
        self.install([KITCHEN, HALL])
        lid = self.kitchen()["id"]
        self.save(toggle=[lid, lid])  # on (all), then off (none)
        self.assertEqual(self.granted_calls(), [HALL])

    def test_no_grouped_control_ever_saves_more_than_it_showed(self):
        # Every grant of the three strings; Save of the card as shown keeps
        # it exactly, and one tap on a line moves only that line, to all or none.
        self.install([KITCHEN, KOFF, HALL])
        every = [KITCHEN, KOFF, HALL]
        for n in range(len(every) + 1):
            for subset in itertools.combinations(every, n):
                with self.subTest(granted=subset):
                    services.save_ha_access("hello", permissions=list(subset))
                    self.assertEqual(self.granted_calls(), sorted(subset))
                    self.save()
                    self.assertEqual(self.granted_calls(), sorted(subset), "an untouched Save changed it")
                    for ln in self.card()["desc"]["lines"]:
                        services.save_ha_access("hello", permissions=list(subset))
                        page = self.manage()
                        self.save(page, toggle=[ln["id"]])
                        want = set(subset) - set(ln["perms"])
                        if not ln["on"]:  # off or mixed: a tap turns it all on
                            want |= set(ln["perms"])
                        self.assertEqual(self.granted_calls(), sorted(want), ln["id"])


# --- 2. scenes approved with the reach the admin saw (Manage) ---------------------

class SceneSeenTests(Base):
    def setUp(self):
        super().setUp()
        self.ha.add("scene.movie", platform="homeassistant", entity_id=["light.kitchen"])
        self.publish(v("1.0.0", SCENE))
        services.install("hello")
        self.token = token_for(self.record())
        # Proposed from use, so the card lists it, ticked (the shape Manage shows).
        HaPickState.objects.update_or_create(install=self.record(), instance="ha", cap="approve:scene",
                                             defaults={"proposed": ["scene.movie"], "confirmed_at": None})

    def approvals(self):
        return {a.scene: a.members_hash for a in HaSceneApproval.objects.filter(install=self.record())}

    def picks(self):
        return sorted(HaTargetPick.objects.filter(install=self.record(), cap="approve:scene")
                      .values_list("target", flat=True))

    def assert_refused(self, resp):
        self.assertContains(resp, html.escape(ha_access_views.SCENE_CHANGED))

    def test_first_approval_refused_when_the_scene_changed_after_render(self):
        page = self.manage()
        self.ha.states["scene.movie"]["entity_id"].append("light.hall")
        resp = self.save(page, toggle=())
        self.assert_refused(resp)
        self.assertEqual((self.approvals(), self.picks()), ({}, []))
        # Manage shows the members as they are now; that Save approves them.
        self.assertIn("Also changes: Hall, Kitchen", resp.content.decode())
        self.save(resp.content.decode(), toggle=())
        self.assertEqual(self.approvals(), {"scene.movie": ha_policy.members_hash(["light.hall", "light.kitchen"])})
        self.assertEqual(self.ha_call(self.token, "scene", "turn_on", "scene.movie").status_code, 200)

    def test_first_approval_with_the_reach_shown_is_stored(self):
        self.save(toggle=())
        self.assertEqual(self.approvals(), {"scene.movie": ha_policy.members_hash(["light.kitchen"])})
        self.assertEqual(self.ha_call(self.token, "scene", "turn_on", "scene.movie").status_code, 200)

    def test_reapproval_refused_when_the_scene_changed_again_after_render(self):
        self.save(toggle=())
        first = self.approvals()["scene.movie"]
        self.ha.states["scene.movie"]["entity_id"].append("light.hall")
        page = self.manage()  # "has changed since you allowed it", still ticked
        self.assertIn("has changed since you allowed it", page)
        self.ha.states["scene.movie"]["entity_id"].append("switch.patio_heater")
        self.assert_refused(self.save(page))
        self.assertEqual(self.approvals(), {"scene.movie": first})
        self.assertEqual(self.reason(self.ha_call(self.token, "scene", "turn_on", "scene.movie")), "changed")
        self.save()  # the re-rendered list, as shown
        self.assertEqual(self.approvals()["scene.movie"], ha_policy.members_hash(
            ["light.hall", "light.kitchen", "switch.patio_heater"]))

    def test_the_service_refuses_a_change_the_view_check_missed(self):
        # The race between the view's check and the write: the service binds it.
        page = self.manage()
        real = ha_policy.scene_reach
        with mock.patch("hub_settings.ha_access_views.stale_scenes", lambda *a: []), \
                mock.patch("broker.ha_policy.scene_reach",
                           lambda inst, s: real(inst, s) if s != "scene.movie" else
                           (["light.hall"], ha_policy.members_hash(["light.hall"]))):
            self.assert_refused(self.save(page, toggle=()))
        self.assertEqual((self.approvals(), self.picks()), ({}, []))

    def test_a_ticked_scene_posted_without_its_hash_is_refused(self):
        data = browser_post(self.manage(), self.save_url(), toggle=())
        data.pop("scene_hash")
        self.assert_refused(self.client.post(self.save_url(), data, follow=True))
        self.assertEqual(self.approvals(), {})

    def test_scene_seen_parses_only_instance_scene_hash(self):
        self.assertEqual(ha_policy.scene_seen(["ha|scene.a=abc", "scene.b=x", "ha|scene.c", "ha|bad id=1",
                                               ("ha|scene.d", "d")]),
                         {("ha", "scene.a"): "abc", ("ha", "scene.d"): "d"})


# --- 3. the install screen's scenes -----------------------------------------------

class InstallSceneTests(Base):
    def setUp(self):
        super().setUp()
        self.ha.add("scene.movie", platform="homeassistant", entity_id=["light.kitchen"])
        self.publish(v("1.0.0", MOVIE))
        p = mock.patch("hub_settings.apps_views.ha_config.instances",
                       return_value=[{"id": "ha", "name": "Home", "site": "", "default": True}])
        p.start()
        self.addCleanup(p.stop)

    def store_url(self):
        return reverse("hub_settings_store_app", args=["hello"])

    def install_from(self, page):
        f = _Form(None)  # the install form has no action: it posts to itself
        f.feed(page)
        data = {}
        for i in f.inputs:
            if i.get("type") == "hidden" or (i.get("type") == "checkbox" and "checked" in i):
                if "disabled" not in i and i.get("name"):
                    data.setdefault(i["name"], []).append(i.get("value", ""))
        self.assertIn("scene_hash", data, "the install screen shows the scene with its hash")
        from broker import jobs

        jobs.inline = True  # the install finishes in the request, as the job would
        self.addCleanup(setattr, jobs, "inline", False)
        resp = self.client.post(self.store_url(), data)
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn("store", resp["Location"], "the install was refused")

    def test_the_reach_shown_is_approved_and_the_first_call_runs(self):
        self.install_from(self.client.get(self.store_url()).content.decode())
        self.assertEqual({a.scene: a.members_hash for a in HaSceneApproval.objects.all()},
                         {"scene.movie": ha_policy.members_hash(["light.kitchen"])})
        self.assertEqual(self.ha_call(token_for(self.record()), "scene", "turn_on", "scene.movie").status_code, 200)
        self.assertFalse(self.card()["needs_save"])

    def test_a_scene_changed_before_install_waits_for_save_on_manage(self):
        page = self.client.get(self.store_url()).content.decode()
        self.ha.states["scene.movie"]["entity_id"].append("light.hall")
        self.install_from(page)
        self.assertIn(MOVIE, self.record().granted_permissions)
        self.assertFalse(HaSceneApproval.objects.exists())
        row = self.card()["desc"]["scenes"][0]["rows"][0]
        self.assertTrue(row["awaiting"])
        self.assertTrue(self.card()["needs_save"])
        manage = self.manage()
        self.assertIn("Until you save, Hello can't run Movie.", manage)
        self.assertRegex(manage, r'<form method="post" action="[^"]*"[^>]* data-save-ready')
        token = token_for(self.record())
        self.assertEqual(self.reason(self.ha_call(token, "scene", "turn_on", "scene.movie")), "changed")
        self.save(manage)
        self.assertEqual(self.ha_call(token, "scene", "turn_on", "scene.movie").status_code, 200)

    def test_an_install_without_the_screen_approves_nothing_it_didnt_show(self):
        services.install("hello", scene_seen={}, by="stefan")
        self.assertFalse(HaSceneApproval.objects.exists())


# --- 4. Choose while Home Assistant is silent ---------------------------------------

class ChooseOutageTests(Base):
    def setUp(self):
        super().setUp()
        self.publish(v("1.0.0", SWITCH_PICK))
        services.install("hello")
        services.save_ha_picks("hello", "ha", "pick:switch.*", ["switch.loose_1"], by="stefan")
        self.url = next(ln for ln in self.card()["desc"]["lines"] if ln["kind"] == "chosen")["url"]
        self.ok_names = self.names

    def silent(self):
        self.names = ha_access.Names(False, {}, {})
        ha_access.forget_names()

    def picks(self):
        return ha_policy.picks(self.record()).get(("ha", "pick:switch.*"))

    def test_a_page_rendered_in_an_outage_offers_no_save(self):
        self.silent()
        page = self.client.get(self.url).content.decode()
        self.assertNotRegex(page, r'<button[^>]*hst-choose-save')
        self.assertNotRegex(page, r'<form[^>]*data-save-ready')
        self.assertNotRegex(page, r'<button[^>]*data-save>')
        boxes = re.findall(r'<input type="checkbox" name="pick"[^>]*>', page)
        self.assertTrue(boxes)
        self.assertTrue(all("disabled" in b for b in boxes))
        self.assertIn('value="switch.loose_1" checked', page)  # what's saved still shows

    def no_save(self, page):
        self.assertNotRegex(page, r'<button[^>]*hst-choose-save')
        self.assertNotRegex(page, r'<button[^>]*data-save>')
        self.assertNotRegex(page, r'<form[^>]*data-save-ready')

    def test_an_outage_between_render_and_save_changes_nothing(self):
        page = self.client.get(self.url).content.decode()
        self.assertIn("hst-choose-save", page)
        self.silent()
        resp = self.client.post(self.url, {"pick": ["switch.loose_2"]}, follow=True)
        page = resp.content.decode()
        self.assertEqual(sorted(self.picks()), ["switch.loose_1"])
        # One amber note (UX §6.1); the ticks are the saved list, not the unsaved picks.
        notes = re.findall(r'<div class="hst-note[^"]*"', page)
        self.assertEqual(notes, ['<div class="hst-note warn"'])
        self.assertIn(html.escape(ha_access_views.HA_UNSAVED), page)
        self.assertNotIn("Nothing changed.", page)
        self.assertIn('value="switch.loose_1" checked', page)
        self.assertNotRegex(page, r'value="switch.loose_2"[^>]* checked')
        self.no_save(page)

    def test_the_post_checks_home_assistant_afresh(self):
        self.client.get(self.url)  # names cached while HA answered
        self.names = ha_access.Names(False, {}, {})  # no forget: the cache still says ok
        self.client.post(self.url, {"pick": []}, follow=True)
        self.assertEqual(sorted(self.picks()), ["switch.loose_1"])

    def test_a_warm_cache_with_home_assistant_down_offers_no_save(self):
        self.assertIn("hst-choose-save", self.client.get(self.url).content.decode())  # cache warm
        self.names = ha_access.Names(False, {}, {})  # HA stops answering; no forget: the cache still says ok
        page = self.client.get(self.url).content.decode()
        self.no_save(page)
        self.assertIn(html.escape(ha_access_views.HA_DOWN), page)
        self.assertIn('value="switch.loose_1" checked', page)
        # and a POST from the earlier page is still refused
        self.client.post(self.url, {"pick": ["switch.loose_2"]}, follow=True)
        self.assertEqual(sorted(self.picks()), ["switch.loose_1"])
        self.names = self.ok_names  # back: Save again (no forget needed: the GET reads afresh)
        self.assertIn("hst-choose-save", self.client.get(self.url).content.decode())

    def test_the_in_page_save_hides_under_the_save_bar(self):
        page = self.client.get(self.url).content.decode()
        self.assertIn("body:has(.hst-dirty.on) .hst-choose-save { display: none; }", page)
        self.assertRegex(page, r'<button class="hst-btn hst-choose-save" type="submit" data-save>Save</button>')


# --- every list a save validates against carries its own flag ---------------------

REAL_LOAD = ha_access._load_names
PHONES = "ha.call:notify.*@pick:notify.*"


class ListFlagTests(Base):
    """``_load_names`` reads three lookups. A failed one is never an empty
    list that reads as "none": the list built from it says it wasn't read."""

    LOOKUPS = ("get_all_states", "get_registry", "get_services")

    def sdk(self, failing=(), services_reply=None, slow=()):
        from bdh_sdk.ha import HAError

        states = [{"entity_id": "switch.loose_1", "attributes": {"friendly_name": "Loose 1"}},
                  {"entity_id": "switch.loose_2", "attributes": {"friendly_name": "Loose 2"}}]
        reg = {"areas": [], "entities": [], "devices": [{"id": "d1", "name": "Phone A"},
                                                         {"id": "d2", "name": "Phone B"}]}
        svcs = {"notify": {"mobile_app_phone_a": {}, "mobile_app_phone_b": {}}}

        def lookup(name, value):
            def f(*a, **kw):
                if name in slow:
                    time.sleep(1)
                if name in failing:
                    raise HAError(f"{name} failed")
                return value
            return f

        def ws(*msgs, instance=None):
            if msgs and msgs[0].get("type") == "get_services":
                return lookup("get_services", [svcs if services_reply is None else services_reply])()
            return [None]
        return mock.patch.multiple("bdh_sdk.ha", get_all_states=lookup("get_all_states", states),
                                   get_registry=lookup("get_registry", reg), ws_commands=ws)

    def real_names(self):
        p = mock.patch("hub_settings.ha_access._load_names", REAL_LOAD)
        p.start()
        self.addCleanup(p.stop)
        ha_access.forget_names()

    def test_no_failed_lookup_reads_as_an_empty_list(self):
        with self.sdk():
            full = REAL_LOAD("ha")
        self.assertTrue(full.ok and full.things and full.phones)
        flags = (("things_ok", "things", "switch.*"), ("phones_ok", "phones", "notify.*"))
        cases = [((f,), None) for f in self.LOOKUPS] + [((), "not a dict"), ((), [])]
        for failing, reply in cases:
            with self.subTest(failing=failing, reply=reply), self.sdk(failing, reply):
                got = REAL_LOAD("ha")
                self.assertFalse(got.ok)
                for flag, attr, pattern in flags:
                    self.assertEqual(got.ok_for(pattern), getattr(got, flag))
                    if getattr(got, flag):  # read: the whole list, as when everything answered
                        self.assertEqual(getattr(got, attr), getattr(full, attr), attr)
                    else:  # not read: empty, and every id in it reads as "can't tell", not "gone"
                        self.assertEqual(getattr(got, attr), {}, attr)
                        some = next(iter(getattr(full, attr)))
                        self.assertTrue(got.get(some)["found"], some)
        with self.sdk(("get_services",)):
            only = REAL_LOAD("ha")
        self.assertEqual((only.things_ok, only.phones_ok), (True, False))

    def test_a_partial_read_isnt_reused(self):
        self.real_names()
        with self.sdk(("get_services",)):
            ha_access.names_for("ha")
        with self.sdk():
            self.assertTrue(ha_access.names_for("ha").phones_ok)

    def phone_setup(self):
        self.publish(v("1.0.0", PHONES))
        services.install("hello")
        self.real_names()
        with self.sdk():
            services.save_ha_picks("hello", "ha", "pick:notify.*", ["notify.mobile_app_phone_a"], by="stefan")
            return next(ln for ln in self.card()["desc"]["all"] if ln["cap"] == "pick:notify.*")["url"]

    def phone_picks(self):
        return sorted(ha_policy.picks(self.record()).get(("ha", "pick:notify.*"), ()))

    def test_a_phone_save_is_refused_whole_when_only_get_services_failed(self):
        url = self.phone_setup()
        # Remove A and add B in one Save, with the entity reads fine and get_services failing.
        with self.sdk(("get_services",)):
            ha_access.forget_names()
            page = self.client.get(url).content.decode()
            self.assertNotRegex(page, r'<button[^>]*data-save>')
            resp = self.client.post(url, {"pick": ["notify.mobile_app_phone_b"]}, follow=True)
        self.assertEqual(self.phone_picks(), ["notify.mobile_app_phone_a"])
        self.assertContains(resp, html.escape(ha_access_views.HA_UNSAVED))

    def test_the_same_phone_save_goes_through_when_get_services_answers(self):
        url = self.phone_setup()
        with self.sdk():
            ha_access.forget_names()
            self.assertRegex(self.client.get(url).content.decode(), r'<button[^>]*data-save>')
            self.client.post(url, {"pick": ["notify.mobile_app_phone_b"]}, follow=True)
        self.assertEqual(self.phone_picks(), ["notify.mobile_app_phone_b"])

    # --- the fresh read before Save uses each list's own source (class) ---------

    def both_pages(self):
        self.publish(v("1.0.0", SWITCH_PICK, PHONES))
        services.install("hello")
        self.real_names()
        with self.sdk():
            services.save_ha_picks("hello", "ha", "pick:switch.*", ["switch.loose_1"], by="stefan")
            services.save_ha_picks("hello", "ha", "pick:notify.*", ["notify.mobile_app_phone_a"], by="stefan")
            lines = self.card()["desc"]["all"]
        return {cap: next(ln["url"] for ln in lines if ln["cap"] == cap)
                for cap in ("pick:switch.*", "pick:notify.*")}

    def saves(self, url):
        return bool(re.search(r'<button[^>]*data-save>', self.client.get(url).content.decode()))

    def warm(self, urls):
        with self.sdk():
            for url in urls.values():
                self.assertTrue(self.saves(url), url)  # every list read: Save, and the cache is warm
        self.assertTrue(ha_access.cached_names("ha").ok)

    def test_a_warm_cache_never_offers_save_for_a_list_that_cant_be_read_now(self):
        urls = self.both_pages()
        # Each list's sources: things = states + registry, phones = get_services
        # (a failed states or registry read reads nothing at all).
        sources = {"pick:switch.*": {"get_all_states", "get_registry"},
                   "pick:notify.*": {"get_all_states", "get_registry", "get_services"}}
        cases = [((f,), None) for f in self.LOOKUPS] + [((), "not a dict"), ((), [])]
        for failing, reply in cases:
            for cap, url in urls.items():
                with self.subTest(failing=failing, reply=reply, page=cap):
                    self.warm(urls)
                    broken = set(failing) | ({"get_services"} if reply is not None else set())
                    with self.sdk(failing, reply):
                        self.assertEqual(self.saves(url), not (broken & sources[cap]))

    def test_rest_healthy_and_only_get_services_failing_offers_no_phone_save(self):
        urls = self.both_pages()
        self.warm(urls)
        with self.sdk(("get_services",)):
            self.assertFalse(self.saves(urls["pick:notify.*"]))
            self.assertTrue(self.saves(urls["pick:switch.*"]))

    def test_a_post_whose_fresh_read_is_slower_than_the_limit_saves_nothing(self):
        urls = self.both_pages()
        posts = {"pick:switch.*": ("switch.loose_2", lambda: ha_policy.picks(self.record())[("ha", "pick:switch.*")],
                                   ["switch.loose_1"]),
                 "pick:notify.*": ("notify.mobile_app_phone_b", self.phone_picks, ["notify.mobile_app_phone_a"])}
        for slow in ("get_all_states", "get_services"):
            for cap, url in urls.items():
                pick, saved, before = posts[cap]
                with self.subTest(slow=slow, page=cap):
                    self.warm(urls)
                    with mock.patch.object(ha_access, "FRESH_TIMEOUT", 0.2), self.sdk(slow=(slow,)):
                        # follow: the refusal's one read-only render is shown (and used up) here
                        resp = self.client.post(url, {"pick": [pick]}, follow=True)
                    self.assertContains(resp, html.escape(ha_access_views.HA_UNSAVED))
                    self.assertEqual(sorted(saved()), before)

    def test_get_and_post_share_one_limit(self):
        self.assertEqual(ha_access.FRESH_TIMEOUT, 5)
        src = pathlib.Path(ha_access_views.__file__).read_text()
        body = src[src.index("def choose("):]
        body = body[:body.index("\ndef ", 1)]
        self.assertNotIn("names_for(i, fresh=True)", body)  # the unbounded read
        self.assertEqual(body.count("fresh_names"), 2)  # GET and POST

    def test_a_fresh_read_slower_than_the_limit_offers_no_save(self):
        urls = self.both_pages()
        for slow in ("get_all_states", "get_services"):
            for cap, url in urls.items():
                with self.subTest(slow=slow, page=cap):
                    self.warm(urls)
                    with mock.patch.object(ha_access, "FRESH_TIMEOUT", 0.2), self.sdk(slow=(slow,)):
                        self.assertFalse(self.saves(url))


# --- class rules --------------------------------------------------------------------

class SeenClassTests(Base):
    def test_every_save_that_can_approve_a_scene_says_what_was_shown(self):
        """Every non-test call of a function that stores scene approvals
        passes ``seen=``, so no admin path approves a reach it didn't show."""
        root = pathlib.Path(__file__).resolve().parent.parent
        names = {"save_ha_access", "_save_ha_access", "save_picks", "store_exact_scenes"}
        bad = []
        for pkg in ("broker", "hub_settings"):
            for f in (root / pkg).rglob("*.py"):
                if "tests" in f.parts or f.name.startswith("test"):
                    continue
                for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
                    if isinstance(node, ast.Call):
                        fn = node.func
                        name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                        if name in names and "seen" not in {k.arg for k in node.keywords}:
                            bad.append(f"{f.relative_to(root)}:{node.lineno} {name}")
        self.assertEqual(bad, [])

    def test_every_scene_toggle_carries_its_hash(self):
        root = pathlib.Path(__file__).parent / "templates" / "hub_settings"
        for name in ("_ha_card.html", "_ha_lines.html"):
            src = (root / name).read_text(encoding="utf-8")
            for m in re.finditer(r'<input type="checkbox" name="(scene|haline)" value="\{\{ r\.[a-z]+ \}\}"', src):
                before = src[max(0, m.start() - 200):m.start()]
                self.assertIn('name="scene_hash"', before, f"{name}: a scene toggle without its hash")

    def test_ha_notes_always_say_which_kind(self):
        root = pathlib.Path(__file__).parent / "templates" / "hub_settings"
        bad = []
        for f in list(root.glob("_ha*.html")) + [root / "ha_choose.html", root / "store_app.html"]:
            for m in re.finditer(r'class="hst-note"(?![^>]*style=)', f.read_text(encoding="utf-8")):
                bad.append(f"{f.name}:{m.start()}")
        self.assertEqual(bad, [])


class DaysLeftTests(Base):
    """The count says how long until Block can actually be chosen: midnight
    (hub time) after the clean days (ha_policy.gate_opens_at)."""

    def zone(self, name):
        p = mock.patch("broker.services.time_zone", return_value=name)
        p.start()
        self.addCleanup(p.stop)
        return ZoneInfo(name)

    def at(self, zone, *args):
        return datetime.datetime(*args, tzinfo=zone)

    def logging_since(self, since):
        from broker.models import HaPolicyState

        HaPolicyState.objects.update_or_create(pk=1, defaults={"mode": "log", "log_since": since})

    def gate_at(self, now):
        with mock.patch("django.utils.timezone.now", return_value=now):
            return ha_policy.gate(), ha_access.mode_view(now)

    def test_whole_days_rounded_up(self):
        self.zone("America/Phoenix")
        g = {"clean_since": datetime.date(2026, 12, 7)}
        opens = ha_policy.gate_opens_at(g["clean_since"])
        self.assertEqual(opens, self.at(ZoneInfo("America/Phoenix"), 2026, 12, 14))
        h = datetime.timedelta(hours=1)
        s1 = datetime.timedelta(seconds=1)
        # days = ceil(seconds left / 86400): exactly 24 h is "1 more day", 48 h is "2".
        for before, want in ((s1, 1), (23 * h, 1), (24 * h - s1, 1), (24 * h, 1), (24 * h + s1, 2),
                             (47 * h, 2), (48 * h, 2), (48 * h + s1, 3), (7 * 24 * h, 7), (7 * 24 * h + s1, 8)):
            with self.subTest(before=before):
                self.assertEqual(ha_access.days_left(g, opens - before), want)
        for after in (datetime.timedelta(0), h, 30 * h):
            self.assertIsNone(ha_access.days_left(g, opens + after))

    def test_the_day_block_becomes_available_shows_no_count(self):
        zone = self.zone("America/Phoenix")
        self.logging_since(self.at(zone, 2026, 12, 6, 4, 25))  # clean from Dec 7; opens Dec 14, 00:00
        g, view = self.gate_at(self.at(zone, 2026, 12, 13, 23, 59))
        self.assertIn("too_new", {p["kind"] for p in g["problems"]})
        self.assertIn("recording for 1 more day.", view["gate_text"])
        for hour in (0, 1, 12, 23):
            with self.subTest(hour=hour):
                g, view = self.gate_at(self.at(zone, 2026, 12, 14, hour, 0))
                self.assertNotIn("too_new", {p["kind"] for p in g["problems"]})
                self.assertNotIn("more day", view["gate_text"])
                self.assertIsNone(ha_access.days_left(g, self.at(zone, 2026, 12, 14, hour, 0)))

    def test_an_offset_change_counts_elapsed_time(self):
        la = self.zone("America/Los_Angeles")
        # Fall back (Nov 1, a 25-hour day): 00:30 PDT is 24.5 h before Nov 2 00:00 PST.
        g = {"clean_since": datetime.date(2026, 10, 26)}
        self.assertEqual(ha_access.days_left(g, self.at(la, 2026, 11, 1, 0, 30)), 2)
        self.assertEqual(ha_access.days_left(g, self.at(la, 2026, 11, 1, 1, 30)), 1)  # 23.5 h
        # Spring forward (Mar 8, a 23-hour day): Mar 7 23:30 PST is 23.5 h before Mar 9 00:00 PDT.
        g = {"clean_since": datetime.date(2026, 3, 2)}
        self.assertEqual(ha_access.days_left(g, self.at(la, 2026, 3, 7, 23, 30)), 1)
        self.assertEqual(ha_access.days_left(g, self.at(la, 2026, 3, 7, 22, 30)), 2)

    def test_fixed_offset_zones(self):
        for name, offset in (("Etc/GMT+7", -7), ("America/Phoenix", -7), ("UTC", 0), ("Asia/Kolkata", 5.5)):
            with self.subTest(zone=name):
                zone = self.zone(name)
                opens = ha_policy.gate_opens_at(datetime.date(2026, 12, 7))
                self.assertEqual(opens.utcoffset(), datetime.timedelta(hours=offset))
                self.assertEqual((opens.astimezone(zone).date(), opens.astimezone(zone).time()),
                                 (datetime.date(2026, 12, 14), datetime.time()))
                g = {"clean_since": datetime.date(2026, 12, 7)}
                self.assertEqual(ha_access.days_left(g, opens - datetime.timedelta(hours=23, minutes=59)), 1)
                self.assertIsNone(ha_access.days_left(g, opens))

    def test_the_count_matches_the_gate_every_hour(self):
        # Class rule: the text shows a count exactly while the gate says too_new,
        # and "1 more day" only in the last 24 hours (24 h itself included),
        # and the count is ceil(time left / 24 h), in zones with and
        # without offset changes, across both 2026 US changes.
        for name, since in (("America/Los_Angeles", (2026, 10, 24, 18, 0)),
                            ("America/Los_Angeles", (2026, 2, 28, 9, 0)),
                            ("Etc/GMT+7", (2026, 10, 24, 18, 0)), ("UTC", (2026, 10, 24, 23, 30))):
            zone = self.zone(name)
            start = self.at(zone, *since)
            self.logging_since(start)
            now = start
            while now < start + datetime.timedelta(days=10):
                g, _ = self.gate_at(now)
                left = ha_access.days_left(g, now)
                too_new = "too_new" in {p["kind"] for p in g["problems"]}
                with self.subTest(zone=name, now=now.isoformat()):
                    self.assertEqual(too_new, left is not None)
                    if left is not None:
                        utc = datetime.timezone.utc
                        to_open = (ha_policy.gate_opens_at(g["clean_since"]).astimezone(utc) - now.astimezone(utc))
                        self.assertEqual(left == 1, to_open <= datetime.timedelta(hours=24))
                        self.assertEqual(left, math.ceil(to_open.total_seconds() / 86400))
                now += datetime.timedelta(minutes=50)
