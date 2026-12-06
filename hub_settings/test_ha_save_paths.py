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
import pathlib
import re
from html.parser import HTMLParser
from unittest import mock

from django.urls import reverse
from django.utils import timezone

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
        self.assertIn("Only part of this is allowed. Turn it on to allow all of it.", page)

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

    def test_an_outage_between_render_and_save_changes_nothing(self):
        page = self.client.get(self.url).content.decode()
        self.assertIn("hst-choose-save", page)
        self.silent()
        resp = self.client.post(self.url, {"pick": ["switch.loose_2"]}, follow=True)
        self.assertContains(resp, html.escape(ha_access_views.HA_SILENT))
        self.assertEqual(sorted(self.picks()), ["switch.loose_1"])

    def test_the_post_checks_home_assistant_afresh(self):
        self.client.get(self.url)  # names cached while HA answered
        self.names = ha_access.Names(False, {}, {})  # no forget: the cache still says ok
        self.client.post(self.url, {"pick": []}, follow=True)
        self.assertEqual(sorted(self.picks()), ["switch.loose_1"])

    def test_the_in_page_save_hides_under_the_save_bar(self):
        page = self.client.get(self.url).content.decode()
        self.assertIn("body:has(.hst-dirty.on) .hst-choose-save { display: none; }", page)
        self.assertRegex(page, r'<button class="hst-btn hst-choose-save" type="submit" data-save>Save</button>')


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
    def at(self, *args):
        from wallscreens.views import _tz

        return datetime.datetime(*args, tzinfo=_tz())

    def gate(self, since):
        return {"log_since": since, "clean_since": since.date() + datetime.timedelta(days=1)}

    def test_the_day_recording_starts_says_seven(self):
        since = self.at(2026, 12, 6, 4, 25)
        self.assertEqual(ha_access.days_left(self.gate(since), self.at(2026, 12, 6, 4, 26)), 7)
        self.assertEqual(ha_access.days_left(self.gate(since), self.at(2026, 12, 6, 23, 59)), 7)

    def test_the_day_before_the_end_says_one(self):
        since = self.at(2026, 12, 6, 4, 25)
        self.assertEqual(ha_access.days_left(self.gate(since), self.at(2026, 12, 12, 10, 0)), 1)
        self.assertEqual(ha_access.days_left(self.gate(since), self.at(2026, 12, 11, 10, 0)), 2)

    def test_a_restarted_clock_counts_from_the_next_midnight(self):
        g = {"log_since": self.at(2026, 12, 1, 9, 0), "clean_since": datetime.date(2026, 12, 6)}
        self.assertEqual(ha_access.days_left(g, self.at(2026, 12, 5, 12, 0)), 8)
        self.assertEqual(ha_access.days_left(g, self.at(2026, 12, 12, 12, 0)), 1)

    def test_the_words(self):
        real = ha_policy.gate
        since = timezone.now() - datetime.timedelta(minutes=5)

        def too_new(day=None):
            g = real(day)
            return {**g, "ok": False, "log_since": since, "clean_since": ha_access._hub_time(since).date()
                    + datetime.timedelta(days=1), "problems": [{"kind": "too_new"}]}
        with mock.patch("broker.ha_policy.gate", too_new):
            self.assertIn("recording for 7 more days.", ha_access.mode_view()["gate_text"])
            with mock.patch("hub_settings.ha_access.days_left", return_value=1):
                self.assertIn("recording for 1 more day.", ha_access.mode_view()["gate_text"])
