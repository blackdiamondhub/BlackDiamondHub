"""Every listing and action a guest reaches through the hub asks
``hub.guest_access`` (#469), the Settings -> What guests see page and the app
card write through it, and the migration's seed is frozen.

Test ids (T2, T5, T11, ...) are the plan's on issue #469. Here the hub's own
test plugins (``HUB_PLUGINS``) stand in for catalog apps: ``shares_decide``
makes the saved list the only thing that decides, so these tests are about the
surfaces asking; the decision itself is tested in ``test_guest_access.py``.
"""
import hashlib
import importlib
import io
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from broker.models import AppInstall
from broker.tests.base import make_install, manifest, reset_broker, supervisor_runs_installs
from hub import guest_access, tools
from hub.plugins import ADMIN, GUEST
from hub.status import lodge_card
from hub.tests import test_tools
from hub.tests.test_tools import PLUGINS
from hub_settings import store as hub_store
from hub_settings.guest_seed import v1
from hub_settings.models import AppSetting, GuestShares

TESTDATA = Path(__file__).resolve().parents[2] / "hub_settings" / "testdata"
# Pinned: v1 is frozen. A change here means the migration would compute a
# different seed on a hub that hasn't migrated yet; write a v2 instead.
V1_SHA256 = "74b9ccd97bbce673b9bfeea31d6a6c404542ddffc08ed2dfb7b241864aaacbb7"
MIGRATION = importlib.import_module("hub_settings.migrations.0012_guest_shares")


def set_shared(*ids):
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(ids), "revision": 1})
    guest_access.invalidate()


def shares_decide(test):
    """The saved list alone decides for the hub's test plugins."""
    patcher = mock.patch.object(guest_access, "guest_can_use", lambda app_id: app_id in guest_access.shared_ids())
    patcher.start()
    test.addCleanup(patcher.stop)


@override_settings(HUB_PLUGINS=PLUGINS)
class SurfaceTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        test_tools.STATE.clear()
        reset_broker()
        self.addCleanup(reset_broker)
        supervisor_runs_installs(self)
        tools.forget()
        self.addCleanup(tools.forget)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        shares_decide(self)
        AppSetting.objects.update_or_create(app_id="hub", key="assistant_apps",
                                            defaults={"value": ["lights", "alarm", "heat"]})
        hub_store.clear()
        set_shared()

    def admin(self):
        self.client.force_login(User.objects.create_user("stefan", is_staff=True))


class ListingTests(SurfaceTestCase):
    """T2: listings leave hidden apps out for guests; admins see them all."""

    def tile_apps(self, mode):
        from hub.modes import tiles_for_mode

        return {str(t.get("id") or "").split(":", 1)[0] for _k, _t, tiles in tiles_for_mode(mode) for t in tiles}

    def test_tiles(self):
        self.assertNotIn("lights", self.tile_apps(GUEST))
        self.assertIn("lights", self.tile_apps(ADMIN))
        set_shared("lights")
        self.assertIn("lights", self.tile_apps(GUEST))

    def test_status_and_quick_actions(self):
        data = self.client.get("/hub/api/status/").json()
        self.assertNotIn("lights", data["status"])
        self.assertEqual(data["shortcuts"], [])
        set_shared("lights")
        cache.clear()
        data = self.client.get("/hub/api/status/").json()
        self.assertIn("lights", data["status"])
        self.assertEqual([s["id"] for s in data["shortcuts"]], ["movie"])

    def test_admin_sees_hidden_apps(self):
        self.admin()
        data = self.client.get("/hub/api/status/").json()
        self.assertIn("lights", data["status"])

    def test_tools_listing(self):
        self.assertEqual(set(tools.catalog(GUEST)), {"hub__status"})
        self.assertIn("heat__get_temp", tools.catalog(ADMIN))
        set_shared("heat")
        tools.forget()
        self.assertIn("heat__get_temp", tools.catalog(GUEST))

    def test_home_summary_leaves_hidden_apps_out(self):
        session = tools.load_session(tools.open_session("voice", "voice")["token"], "voice")
        answer = tools.call(session, "hub__status", {})
        self.assertNotIn("Lights", [a["app"] for a in answer["result"]["apps"]])

    def test_view_endpoint(self):
        resp = self.client.get("/hub/api/view/")
        self.assertEqual(resp["Cache-Control"], "private, no-store")
        before = resp.json()
        self.assertEqual(before["apps"], [])
        set_shared("lights")
        after = self.client.get("/hub/api/view/").json()
        self.assertEqual(after["apps"], ["lights"])
        self.assertNotEqual(before["sig"], after["sig"])
        self.assertEqual(self.client.get("/hub/api/view/").json()["sig"], after["sig"])


class ActionTests(SurfaceTestCase):
    """T2: actions on a hidden app answer like an unknown one and never run."""

    def test_shortcut(self):
        hidden = self.client.post("/hub/api/shortcut/lights/movie/")
        unknown = self.client.post("/hub/api/shortcut/nosuch/movie/")
        self.assertEqual((hidden.status_code, hidden.json()), (unknown.status_code, unknown.json()))
        self.assertEqual(hidden.status_code, 404)
        self.assertNotIn("ran", test_tools.STATE)
        set_shared("lights")
        self.assertEqual(self.client.post("/hub/api/shortcut/lights/movie/").status_code, 200)

    def test_action(self):
        post = {"row": "", "action": "all_off"}
        hidden = self.client.post("/hub/api/action/lights/", post)
        unknown = self.client.post("/hub/api/action/nosuch/", post)
        self.assertEqual((hidden.status_code, hidden.json()), (unknown.status_code, unknown.json()))
        self.assertEqual(hidden.status_code, 404)
        self.assertNotIn("acted", test_tools.STATE)

    def test_tool_call(self):
        session = tools.load_session(tools.open_session("voice", "voice")["token"], "voice")
        hidden = tools.call(session, "heat__get_temp", {"room": "den"})
        unknown = tools.call(session, "nosuch__tool", {})
        self.assertEqual(hidden, tools.NOT_AVAILABLE)
        self.assertEqual(unknown, tools.NOT_AVAILABLE)
        self.assertNotIn("calls", test_tools.STATE)

    def test_tool_hidden_mid_conversation(self):
        # Continuing conversation: each call asks again.
        set_shared("heat")
        session = tools.load_session(tools.open_session("voice", "voice")["token"], "voice")
        self.assertTrue(tools.call(session, "heat__get_temp", {"room": "den"})["ok"])
        set_shared()
        tools.forget()
        self.assertEqual(tools.call(session, "heat__get_temp", {"room": "den"}), tools.NOT_AVAILABLE)

    def test_assist_push_says_nothing_about_a_hidden_app(self):
        from hub import assist

        session = {"sid": "s1", "kind": tools.VOICE, "bind": None}
        got = assist.push(session, "open", "/apps/lights/", "lights")
        self.assertEqual(tuple(got)[-1], "not_available")
        set_shared("lights")
        self.assertNotEqual(tuple(assist.push(session, "open", "/apps/lights/", "lights"))[-1], "not_available")


class NeverWidensTests(SurfaceTestCase):
    """T5: sharing an app gives guests only what the app already offers guests."""

    def test_share_keeps_admin_only_parts_admin_only(self):
        set_shared("lights", "alarm", "heat")
        names = set(tools.catalog(GUEST))
        for admin_only in ("heat__unlock", "lights__shortcut__lock_up", "alarm__action__house__arm"):
            self.assertNotIn(admin_only, names)
        self.assertNotIn("alarm", self.client.get("/hub/api/status/").json()["status"])
        resp = self.client.post("/hub/api/action/alarm/", {"row": "house", "action": "arm"})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.client.post("/hub/api/shortcut/lights/lock_up/").status_code, 404)


class LodgeCardTests(SurfaceTestCase):
    """T10: the lodge card is always shown (its app needn't be shared); its
    link only when the viewer may open the target."""

    def card(self, mode):
        from hub import status
        from hub.plugins import PluginSpec

        value = {"title": "The Smiths", "level": "info", "url": "/apps/lights/", "alerts": []}
        lodge = PluginSpec(id="lodge", app="lodge", card="hub.tests.test_hub.demo_card")
        with override_settings(HUB_PLUGINS=PLUGINS + (lodge,)), \
                mock.patch.object(status, "_gather", return_value={("card", "lodge"): {"value": value, "stale": False}}), \
                mock.patch.object(status, "current_stay", return_value=None):
            return lodge_card(mode)

    def test_card_link_follows_its_target(self):
        card = self.card(GUEST)
        self.assertEqual(card["title"], "The Smiths")
        self.assertIsNone(card["url"])
        self.assertEqual(self.card(ADMIN)["url"], "/apps/lights/")
        set_shared("lights")
        self.assertEqual(self.card(GUEST)["url"], "/apps/lights/")


class IndirectSharingTests(TestCase):
    """T15: the documented exception. A shared consumer may show data a hidden
    producer feeds it through the hub (events, shared data); the hub doesn't
    follow data, it gates apps."""

    def test_hidden_producer_feeds_a_shared_consumer(self):
        from broker import events_bridge  # noqa: F401  (the path the data takes)

        guest_access.invalidate()
        set_shared("consumer")
        with mock.patch.object(guest_access, "guest_can_use", lambda a: a in guest_access.shared_ids()):
            self.assertTrue(guest_access.allowed("consumer", GUEST))
            self.assertFalse(guest_access.allowed("producer", GUEST))


@override_settings(HUB_PLUGINS=())
class GuestsPageTests(TestCase):
    """The Settings page (T12) and the app card: writes go through the helper."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        supervisor_runs_installs(self)
        for app_id in ("cams", "timers"):
            make_install(app_id, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                         manifest=manifest(id=app_id))
        make_install("ota", runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                     manifest=manifest(id="ota", tiles=[], hooks=[]))
        make_install("arctic", runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                     manifest=manifest(id="arctic", kind="connector", tiles=[], hooks=[]))
        set_shared("cams")
        self.staff = User.objects.create_user("stefan", is_staff=True)

    def url(self):
        return reverse("hub_settings_guests")

    def revision(self):
        return guest_access.saved()[1]

    def test_non_staff_are_sent_to_sign_in(self):
        self.assertEqual(self.client.get(self.url()).status_code, 302)
        self.client.force_login(User.objects.create_user("guest"))
        resp = self.client.post(self.url(), {"revision": self.revision(), "show": ["cams", "timers"]})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(guest_access.saved()[0], ["cams"])

    def test_page_lists_shareable_and_locked(self):
        self.client.force_login(self.staff)
        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["id"] for r in resp.context["apps"]], ["cams", "timers"])
        self.assertEqual([r["id"] for r in resp.context["locked"]], ["ota"])
        # The connector has no row and no switch (the settings sidebar may still link it).
        self.assertNotContains(resp, 'id="app-arctic"')
        self.assertNotContains(resp, 'value="arctic"')

    def test_save(self):
        self.client.force_login(self.staff)
        resp = self.client.post(self.url(), {"revision": self.revision(), "show": ["timers"]})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(guest_access.saved()[0], ["timers"])

    def test_hide_all(self):
        self.client.force_login(self.staff)
        self.client.post(self.url(), {"revision": self.revision()})
        self.assertEqual(guest_access.saved()[0], [])

    def test_stale_revision_is_a_conflict(self):
        self.client.force_login(self.staff)
        stale = self.revision()
        guest_access.share("timers", True, by="other")
        resp = self.client.post(self.url(), {"revision": stale, "show": []})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(guest_access.saved()[0], ["cams", "timers"])

    def test_ineligible_app_rejected(self):
        self.client.force_login(self.staff)
        resp = self.client.post(self.url(), {"revision": self.revision(), "show": ["ota"]})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(guest_access.saved()[0], ["cams"])
        resp = self.client.post(self.url(), {"revision": "x"})
        self.assertEqual(resp.status_code, 400)

    def test_csrf_required(self):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.staff)
        resp = strict.post(self.url(), {"revision": self.revision(), "show": []})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(guest_access.saved()[0], ["cams"])

    def test_app_card(self):
        from hub_settings import guests_views

        self.assertTrue(guests_views.card("cams")["shared"])
        self.assertIsNone(guests_views.card("arctic"))
        self.assertIsNone(guests_views.card("nosuch"))
        self.assertFalse(guests_views.card("ota")["eligible"])


def load_fixture(name):
    data = json.loads((TESTDATA / name).read_text())
    for row in data["installs"]:
        for key in ("manifest_fetched_at", "version_changed"):
            if row.get(key):
                row[key] = datetime.fromisoformat(row[key])
    return data


def seed_of(data, quick=None):
    return v1.compute(data["installs"], data["quick"] if quick is None else quick, data["assistant_apps"])


class SeedTests(TestCase):
    """T11: the migration's seed (frozen v1) and the read-only dry run."""

    def test_v1_is_frozen(self):
        self.assertEqual(hashlib.sha256(Path(v1.__file__).read_bytes()).hexdigest(), V1_SHA256)
        self.assertEqual(MIGRATION.v1_sha256(), V1_SHA256)

    def test_live_snapshots(self):
        # Inputs read from both hubs (read-only) while planning #469; R-4: the
        # exact lists reviewed on the issue, not just their sizes.
        self.assertEqual(seed_of(load_fixture("guest_seed_mi.json"))["apps"], [
            "announcements", "cameras", "flights", "hub_calendar", "pagliacci", "petkit", "speakers", "timers",
            "weather", "wifi"])
        self.assertEqual(seed_of(load_fixture("guest_seed_sp.json"))["apps"], [
            "announcements", "cameras", "device_control", "fireplace", "frame", "gemstone", "hub_calendar",
            "lift_status", "radiant", "restaurants", "shuttle", "snow_report", "speakers", "sunpeaks_events",
            "sunpeaks_webcams", "timers", "weather", "wifi"])
        self.assertNotIn("stays", seed_of(load_fixture("guest_seed_sp.json"))["apps"])

    def test_saved_quick_action_prefs(self):
        # A non-empty Quick actions setting (``modes``): an app limited to
        # admins loses its "quick" reason; one open to guests keeps it.
        data = load_fixture("guest_seed_sp.json")
        base = seed_of(data, quick={})
        limited = seed_of(data, quick={"modes": {"fireplace": ["admin"], "device_control": ["admin", "guest"]}})
        self.assertIn("quick", base["reasons"]["fireplace"])
        self.assertNotIn("quick", limited["reasons"].get("fireplace", []))
        self.assertIn("quick", limited["reasons"]["device_control"])

    def row(self, app_id="cams", **kw):
        out = {"app_id": app_id, "enabled": True, "runtime": "container", "version": "1.0",
               "manifest": {"id": app_id, "version": "1.0", "hooks": [],
                            "tiles": [{"title": "C", "url": "/c/", "section": "lodge", "modes": ["guest", "admin"]}]},
               "manifest_fetched_at": timezone.now(), "version_changed": None}
        out.update(kw)
        return out

    def test_skip_reasons(self):
        now = timezone.now()
        rows = [
            self.row("ok"),
            self.row("off", enabled=False),
            self.row("local", runtime="local"),
            self.row("none", manifest=None),
            self.row("bad", manifest={"id": "other"}),
            self.row("stale", version="2.0"),
            self.row("updating", manifest_fetched_at=now, version_changed=now + timedelta(seconds=1)),
            self.row("conn", manifest={"id": "conn", "kind": "connector", "hooks": [], "tiles": []}),
        ]
        got = v1.compute(rows)
        self.assertEqual(got["apps"], ["ok"])
        self.assertEqual(got["skipped"], {"off": "disabled", "local": "not a container app", "none": "no manifest",
                                          "bad": "malformed manifest", "stale": "stale manifest",
                                          "updating": "stale manifest", "conn": "connector"})

    def test_legacy_manifest_without_a_version(self):
        # T29: a manifest stored before versions were recorded is seeded.
        row = self.row("old")
        del row["manifest"]["version"]
        self.assertEqual(v1.compute([row])["apps"], ["old"])

    def test_settings_sources(self):
        self.assertEqual(MIGRATION.raw_setting(AppSetting, "quick"), (None, "default"))
        with mock.patch.dict("os.environ", {"BDH_HUB_QUICK": '{"modes": {}}'}):
            self.assertEqual(MIGRATION.raw_setting(AppSetting, "quick")[1], "env")
        with override_settings(BDH_HUB_ASSISTANT_APPS="timers"):
            self.assertEqual(MIGRATION.raw_setting(AppSetting, "assistant_apps"), ("timers", "settings"))
        AppSetting.objects.create(app_id="hub", key="quick", value={"modes": {}})
        self.assertEqual(MIGRATION.raw_setting(AppSetting, "quick")[1], "db")

    def test_migration_keeps_an_existing_row(self):
        # The row is the marker: running forwards again changes nothing.
        from django.apps import apps

        set_shared("x")
        MIGRATION.forwards(apps, None)
        self.assertEqual(GuestShares.objects.get(pk=1).apps, ["x"])

    def test_migration_seeds_when_there_is_no_row(self):
        from django.apps import apps

        GuestShares.objects.all().delete()
        make_install("cams", runtime=AppInstall.CONTAINER, version="1.2.0", manifest_fetched_at=timezone.now())
        MIGRATION.forwards(apps, None)
        row = GuestShares.objects.get(pk=1)
        self.assertEqual((row.apps, row.updated_by, row.seed["sha256"]), (["cams"], "migration", V1_SHA256))

    def test_no_row_fails_closed(self):
        GuestShares.objects.all().delete()
        guest_access.invalidate()
        self.assertEqual(guest_access.shared_ids(), frozenset())
        self.assertFalse(guest_access.has_list())

class DryRunTests(TransactionTestCase):
    """T11: ``guest_seed --dry-run`` runs in a READ ONLY transaction (its own,
    so not inside a TestCase's)."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        set_shared()

    def test_dry_run_writes_nothing(self):
        make_install("cams", runtime=AppInstall.CONTAINER, version="1.2.0", manifest_fetched_at=timezone.now())
        before = list(GuestShares.objects.values())
        out = io.StringIO()
        call_command("guest_seed", "--dry-run", "--json", stdout=out)
        got = json.loads(out.getvalue())
        self.assertEqual(got["seed"], ["cams"])
        self.assertEqual(got["only_in_seed"], ["cams"])
        self.assertEqual(list(GuestShares.objects.values()), before)

    def test_dry_run_transaction_is_read_only(self):
        if connection.vendor != "postgresql":
            self.skipTest("READ ONLY is a Postgres transaction mode")
        from django.db import DatabaseError

        from hub_settings.management.commands import guest_seed

        real = MIGRATION.seed_inputs

        def writes(*args):
            GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["sneaky"]})
            return real(*args)

        with mock.patch.object(MIGRATION, "seed_inputs", writes), self.assertRaises(DatabaseError):
            guest_seed.dry_run()

    def test_refuses_without_dry_run(self):
        with self.assertRaises(CommandError):
            call_command("guest_seed", stdout=io.StringIO())


class UXHomeTests(SurfaceTestCase):
    """UX 8 (the lodge card keeps its section) and UX 11 (the empty guest home)."""

    def test_ux8_lodge_section_kept_for_a_guest_with_a_card(self):
        from BlackDiamondHub import views

        lodge = {"kind": "lodge", "id": "hub:lodge"}
        everything = [("main", "Main", [{"kind": "app", "id": "heat"}]), ("mountain", "Outside", [lodge])]
        card = {"title": "The Smiths"}
        with mock.patch.object(views, "tiles_for_mode", return_value=everything) as every:
            # Nothing shared lives in the lodge's section: it's added back, alone.
            self.assertEqual(views._guest_sections(GUEST, [], card), [("mountain", "Outside", [lodge])])
            every.assert_called_with(GUEST, include_empty=True)
            # Without a card, or for an admin, the sections are left alone.
            self.assertEqual(views._guest_sections(GUEST, [], None), [])
            self.assertEqual(views._guest_sections(ADMIN, [], card), [])
            shown = [("main", "Main", [{"kind": "app", "id": "heat"}])]
            self.assertEqual(views._guest_sections(GUEST, shown, card), everything)

    def voice_spec(self, default="hey_jarvis"):
        from bdh_sdk.plugins import CHOICE, Setting

        words = (("hey_jarvis", "Hey Jarvis"), ("alexa", "Alexa"), ("hey_juniper", "Hey Juniper"))
        return mock.Mock(id="voice", settings=[Setting("wake_word", "Wake word", CHOICE, default, choices=words)])

    def with_voice(self, spec):
        from hub_settings import assistant_switch

        for name, value in (("installed", True), ("_voice_spec", spec)):
            patcher = mock.patch.object(assistant_switch, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_ux11_empty_home_has_the_wake_line_only_while_the_assistant_is_on(self):
        from BlackDiamondHub import views
        from hub_settings import assistant_switch

        self.with_voice(self.voice_spec())
        AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "hey_juniper"})
        self.assertEqual(views._empty_home(GUEST, [], None), {"wake": "Hey Juniper"})
        assistant_switch.set_enabled(False, "admin")
        self.assertEqual(views._empty_home(GUEST, [], None), {"wake": ""})
        with mock.patch.object(assistant_switch, "installed", return_value=False):
            self.assertEqual(views._empty_home(GUEST, [], None), {"wake": ""})
        # Not empty: a card, or anything to tap; an admin never gets it.
        self.assertIsNone(views._empty_home(GUEST, [], {"title": "x"}))
        self.assertIsNone(views._empty_home(GUEST, [("main", "Main", [{"kind": "app"}])], None))
        self.assertIsNone(views._empty_home(ADMIN, [], None))

    def test_r3_ux2_wake_line_shows_the_word_the_voice_app_is_set_to(self):
        # Round 3, UX 2: never hardcoded. A non-default word is shown as set;
        # with nothing saved, the setting's own default; and when the hub
        # can't tell (no such setting, a value its choices don't name), no line.
        from hub_settings import assistant_switch

        self.with_voice(self.voice_spec())
        self.assertEqual(assistant_switch.wake_phrase(), "Hey Jarvis", "the setting's default")
        AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "alexa"})
        self.assertEqual(assistant_switch.wake_phrase(), "Alexa")
        AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "hey_unknown"})
        self.assertEqual(assistant_switch.wake_phrase(), "")
        with mock.patch.object(assistant_switch, "_voice_spec", return_value=mock.Mock(id="voice", settings=[])):
            self.assertEqual(assistant_switch.wake_phrase(), "")
        with mock.patch.object(assistant_switch, "_voice_spec", return_value=None):
            self.assertEqual(assistant_switch.wake_phrase(), "")

    def test_ux11_empty_home_page(self):
        from BlackDiamondHub import views
        from hub_settings import assistant_switch

        self.with_voice(self.voice_spec())
        AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "alexa"})
        with mock.patch.object(views, "tiles_for_mode", return_value=[]), \
                mock.patch.object(views, "lodge_card", return_value=None):
            resp = self.client.get("/")
            self.assertContains(resp, 'id="hub-empty"')
            self.assertContains(resp, "Say “Alexa” to ask a question.")
            # The empty-home block itself names no other word. (The Voice switch's own
            # "Listening for" label predates #469; raised with the lead separately.)
            block = re.search(r'id="hub-empty".*?</section>', resp.content.decode(), re.S).group(0)
            self.assertNotIn("Juniper", block)
            AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "nonsense"})
            resp = self.client.get("/")
            self.assertContains(resp, 'id="hub-empty"')
            self.assertNotContains(resp, "to ask a question", msg_prefix="an unreadable word: no line")
            AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "alexa"})
            assistant_switch.set_enabled(False, "admin")
            resp = self.client.get("/")
            self.assertContains(resp, 'id="hub-empty"')
            self.assertNotContains(resp, "to ask a question")
            self.admin()
            self.assertNotContains(self.client.get("/"), 'id="hub-empty"')

    # Every wake word the voice app offers, by label or id. None may be written
    # into the hub's own templates or scripts; each page names the configured one.
    WAKE_WORDS = re.compile(r"hey[\s_-]*(juniper|jarvis|mycroft)|\balexa\b", re.I)

    def test_ux2_no_wake_word_is_hardcoded_in_any_hub_template_or_script(self):
        from django.apps import apps as registry
        from django.conf import settings

        base = Path(settings.BASE_DIR).resolve()
        roots = [Path(d) for t in settings.TEMPLATES for d in t.get("DIRS", ())]
        # An entry may be Django's (prefix, path) form, like the SDK's shared UI.
        roots += [Path(d[1] if isinstance(d, (tuple, list)) else d) for d in settings.STATICFILES_DIRS]
        for config in registry.get_app_configs():
            for sub in ("templates", "static"):
                path = Path(config.path) / sub
                if path.resolve().is_relative_to(base):  # the hub's code, not installed packages
                    roots.append(path)
        checked, found = 0, []
        for root in roots:
            for path in root.rglob("*"):
                if path.suffix not in (".html", ".js", ".txt") or "site-packages" in path.parts:
                    continue
                checked += 1
                text = path.read_text(errors="ignore")
                # "Alexa speaks the text" is Amazon's speakers on the Speech page, not a wake word.
                text = text.replace("Alexa speaks", "")
                found += [f"{path.relative_to(base)}: {m.group(0)}" for m in self.WAKE_WORDS.finditer(text)]
        self.assertGreater(checked, 20, "the scan found the hub's templates")
        self.assertEqual(found, [], "a wake word is hardcoded; read it with assistant_switch.wake_phrase()")

    def test_voice_switch_is_a_switch_checked_when_on(self):
        # role="switch": checked means on. The server-rendered state, both ways.
        from hub_settings import assistant_switch

        self.with_voice(self.voice_spec())
        for on in (True, False):
            with self.subTest(on=on):
                assistant_switch.set_enabled(on, "admin")
                html = self.client.get("/").content.decode()
                tag = re.search(r'<button[^>]*id="va-tog".*?>', html, re.S).group(0)
                want = "true" if on else "false"
                self.assertIn(f'data-on="{want}"', tag)
                self.assertIn('role="switch"', tag)
                self.assertIn(f'aria-checked="{want}"', tag)
                self.assertNotIn("aria-pressed", tag)

    # The class: a toggle's aria-pressed or aria-checked is written from its own
    # state, never the inverse. Flags `x ? 'false' : 'true'` and
    # `yesno:'false,true'` next to either anywhere in the hub's templates and scripts.
    INVERTED_PRESSED = re.compile(
        r"aria-(?:pressed|checked)[^\n]{0,80}?(\?\s*['\"]false['\"]\s*:\s*['\"]true['\"]|yesno:\s*['\"]false,true['\"])")

    def test_no_toggle_writes_an_inverted_state(self):
        from django.conf import settings

        base = Path(settings.BASE_DIR).resolve()
        checked, found = 0, []
        for path in base.rglob("*"):
            if path.suffix not in (".html", ".js") or {"node_modules", "site-packages", "staticfiles", ".git"} & set(path.parts):
                continue
            text = path.read_text(errors="ignore")
            if "aria-pressed" not in text and "aria-checked" not in text:
                continue
            checked += 1
            found += [f"{path.relative_to(base)}: {m.group(0)}" for m in self.INVERTED_PRESSED.finditer(text)]
        self.assertGreater(checked, 2, "the scan found the hub's toggles")
        self.assertEqual(found, [], "aria-pressed/aria-checked must be true when the toggle is on")

    def test_ux2_every_page_names_the_configured_wake_word(self):
        """Set to Alexa: the home switch (guest and admin), the empty guest
        home and Settings -> Voice assistant say "Alexa" and no other word.
        With no word the hub can read, they name none (never a fallback)."""
        from BlackDiamondHub import views

        self.with_voice(self.voice_spec())
        AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "alexa"})

        def words(html):
            return {m.group(0).lower() for m in self.WAKE_WORDS.finditer(html)}

        def pages():
            guest = Client()
            out = {"guest home": guest.get("/").content.decode()}
            with mock.patch.object(views, "tiles_for_mode", return_value=[]), \
                    mock.patch.object(views, "lodge_card", return_value=None):
                out["empty guest home"] = guest.get("/").content.decode()
            self.client.force_login(User.objects.get_or_create(username="stefan", defaults={"is_staff": True})[0])
            out["admin home"] = self.client.get("/").content.decode()
            out["settings"] = self.client.get(reverse("hub_settings_assistant")).content.decode()
            return out

        for name, html in pages().items():
            with self.subTest(name):
                self.assertEqual(words(html), {"alexa"})
        self.assertIn("Listening for “Alexa”", pages()["guest home"])
        # Phones hide the "Listening for" line, so the switch's label names the word too.
        self.assertIn('aria-label="Voice assistant on, listening for “Alexa”. Tap to turn it off"', pages()["guest home"])
        self.assertIn('data-wake="Alexa"', pages()["guest home"])
        # The word is what it listens for, not the assistant's name.
        self.assertIn("Turn the voice assistant on or off. Off, it stops listening for “Alexa”. Camera talk-back still works.</p>",
                      pages()["settings"])

        AppSetting.objects.update_or_create(app_id="voice", key="wake_word", defaults={"value": "nonsense"})
        for name, html in pages().items():
            with self.subTest(f"{name}, unreadable"):
                self.assertEqual(words(html), set())
        self.assertIn('<small class="va-on">Listening</small>', pages()["guest home"])
        self.assertIn('aria-label="Voice assistant on. Tap to turn it off"', pages()["guest home"])
        self.assertIn("Turn the voice assistant on or off. Camera talk-back still works even when it's off.</p>",
                      pages()["settings"])


class UXQuickActionsTests(SurfaceTestCase):
    """UX 6: a hidden app's Guest box shows what guests get and keeps the saved choice."""

    def setUp(self):
        super().setUp()
        # The test plugins have no install rows; treat none as hub-local.
        patcher = mock.patch.object(guest_access, "local_ids", return_value=set())
        patcher.start()
        self.addCleanup(patcher.stop)

    def lights(self):
        from hub import quick
        from hub_settings import views

        return next(a for a in views._quick_apps(quick.prefs()) if a["id"] == "lights")

    def guest_box(self, app):
        return next(m for m in app["modes"] if m["id"] == GUEST)

    def test_ux6_hidden_app_guest_box_unchecked_and_kept(self):
        app = self.lights()
        box = self.guest_box(app)
        self.assertEqual((box["on"], box["kept"], box["hidden"]), (False, True, True))
        movie = next(b for b in app["buttons"] if b["id"] == "movie")
        self.assertNotIn(GUEST, movie["shown"])
        self.assertIn(GUEST, movie["modes"])
        set_shared("lights")
        box = self.guest_box(self.lights())
        self.assertEqual((box["on"], box["kept"], box["hidden"]), (True, False, False))
        self.assertIn(GUEST, next(b for b in self.lights()["buttons"] if b["id"] == "movie")["shown"])

    def test_ux6_guest_turned_off_is_not_kept(self):
        from hub import quick

        AppSetting.objects.update_or_create(
            app_id=quick.QUICK_APP, key=quick.QUICK_KEY,
            defaults={"value": {"grouped": False, "pinned": [], "order": [], "modes": {"lights": [ADMIN]}}})
        box = self.guest_box(self.lights())
        self.assertEqual((box["on"], box["kept"]), (False, False))

    def test_ux6_page_and_save_keep_the_stored_choice(self):
        from hub import quick

        self.admin()
        url = reverse("hub_settings_quick")
        self.assertContains(self.client.get(url), 'data-kept="1"')
        # What the page's state() posts for a hidden app: the kept Guest box too.
        posted = {"grouped": False, "pinned": [], "order": [], "modes": {"lights": [GUEST, ADMIN]}}
        self.client.post(url, {"quick": json.dumps(posted)})
        set_shared("lights")
        self.assertTrue(quick.app_allows(quick.prefs(), "lights", GUEST))


class UXSettingsTests(GuestsPageTests):
    """UX 3 (counts), UX 9 (what guests get with nothing shared), UX 10 (the Manage Guests row)."""

    def test_ux3_counts_leave_disabled_apps_out(self):
        make_install("flights", runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                     manifest=manifest(id="flights"), enabled=False)
        set_shared("cams", "flights")
        self.client.force_login(self.staff)
        ctx = self.client.get(self.url()).context
        self.assertEqual((ctx["shown"], ctx["hidden"], ctx["disabled"]), (1, 1, 1))

    def test_ux9_what_guests_get_with_nothing_shared(self):
        from hub.plugins import PluginSpec
        from hub_settings import guests_views

        self.assertEqual(guests_views.guests_only_get(), "a welcome message")
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(self.url()), "a welcome message")
        lodge = PluginSpec(id="lodge", app="lodge", card="hub.tests.test_hub.demo_card")
        with override_settings(HUB_PLUGINS=(lodge,)):
            self.assertEqual(guests_views.guests_only_get(), "the lodge card")

    def test_ux10_manage_guests_row(self):
        from hub_settings.apps_views import _guests_row

        link = reverse("hub_settings_guests")

        def row(app_id):
            return _guests_row(AppInstall.objects.get(app_id=app_id))

        self.assertEqual(row("cams"), {"value": "Shown", "link": f"{link}#app-cams", "locked": False})
        self.assertEqual(row("timers"), {"value": "Hidden", "link": f"{link}#app-timers", "locked": False})
        self.assertEqual(row("ota"), {"value": "Always needs sign-in", "link": "", "locked": True})
        self.assertEqual(row("arctic"), {"value": "Always needs sign-in", "link": "", "locked": True})
        make_install("voice", runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                     manifest=manifest(id="voice"))
        self.assertEqual(row("voice"), {"value": "Follows the Voice assistant switch on the home screen",
                                        "link": "", "locked": False})

    def manage_row(self, app_id):
        """The rendered Guests row on the app's Manage page."""
        import re

        self.client.force_login(self.staff)
        html = self.client.get(reverse("hub_settings_app_manage", args=[app_id])).content.decode()
        found = re.search(r'<(?:a|div) class="hst-row[^"]*"[^>]*id="ap-guests"[^\n]*', html)
        self.assertIsNotNone(found, f"no Guests row on {app_id}'s Manage page")
        return found.group(0)

    def test_r3_ux1_locked_app_row_has_the_lock_and_no_link(self):
        for app_id in ("ota", "arctic"):
            with self.subTest(app_id):
                got = self.manage_row(app_id)
                self.assertIn("Always needs sign-in", got)
                self.assertIn("fa-lock", got)
                self.assertNotIn("href", got)
                self.assertNotIn("Change", got)
        shared = self.manage_row("cams")
        self.assertIn('href="', shared)
        self.assertNotIn("fa-lock", shared)

    def test_r3_reviewer6_ux3_voice_manage_page_has_a_static_guests_row(self):
        make_install("voice", runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                     manifest=manifest(id="voice"))
        got = self.manage_row("voice")
        self.assertIn("<b>Guests</b>", got)
        self.assertIn("Follows the Voice assistant switch on the home screen", got)
        self.assertNotIn("href", got)
        self.assertNotIn("checkbox", got)
        self.assertNotIn("fa-lock", got)

    def test_ux10_rows_link_to_their_anchor(self):
        self.client.force_login(self.staff)
        resp = self.client.get(self.url())
        for app_id in ("cams", "timers", "ota"):
            self.assertContains(resp, f'id="app-{app_id}"')
