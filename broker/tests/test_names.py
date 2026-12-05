"""Naming apps (#483): ``broker.names`` and the snapshot it reads.

What every surface calls an app: the catalog's name, else a tile title, else
(only then) the id made readable. Icons: the spec's resolved tile icon as is,
a manifest's normalised like ``remote._tiles``, else a validated catalog URL.
Naming never waits on the network. ``hub/tests/test_names_guard.py`` keeps
every surface on these helpers.
"""
import threading
import time
from unittest.mock import patch

import httpx
from django.template import Context, Template
from django.test import SimpleTestCase

from bdh_sdk import PluginSpec, Tile
from broker import catalog, names, remote, starting
from broker.models import AppInstall
from hub import provides, quick

from .base import MANIFEST
from .test_supervisor import CatalogTestCase, catalog_data, version

ICON = ("https://raw.githubusercontent.com/blackdiamondhub/bdh-app-sunpeaks-events/v1.2.0b3/"
        "sunpeaks_events/static/sunpeaks_events/hub/icon.svg")
DATA = {"schema": 1, "apps": {
    "sunpeaks_events": {"name": "Sun Peaks Events", "repo": "blackdiamondhub/bdh-app-sunpeaks-events",
                        "icon": ICON, "versions": []},
    "rheem_hpwh": {"name": "Rheem Water Heater", "repo": "blackdiamondhub/bdh-connector-rheem-hpwh",
                   "versions": []},
    "petkit": {"name": "PetKit", "repo": "blackdiamondhub/bdh-app-petkit", "versions": []},
    "lift_status": {"name": "", "repo": "blackdiamondhub/bdh-app-lift-status", "versions": []},
}}


def _tile(title="Events", icon="sunpeaks_events/hub/icon.svg"):
    return Tile(title=title, url_name="hub_settings_location", icon=icon, section="more")


def _snapshot(data):
    return patch.object(catalog, "snapshot", return_value=data)


class NameTests(SimpleTestCase):
    def test_catalog_name_wins_over_tile_title_and_id(self):
        spec = PluginSpec(id="sunpeaks_events", app="sunpeaks_events", tiles=(_tile("Events"),))
        self.assertEqual(names.app_name("sunpeaks_events", spec=spec, data=DATA), "Sun Peaks Events")
        self.assertEqual(names.app_name("petkit", manifest={"tiles": [{"title": "Petkit"}]}, data=DATA), "PetKit")

    def test_tile_title_when_the_catalog_has_no_name(self):
        spec = PluginSpec(id="lift_status", app="lift_status", tiles=(_tile("Lift Status"),))
        self.assertEqual(names.app_name("lift_status", spec=spec, data=DATA), "Lift Status")
        self.assertEqual(names.app_name("in_process", spec=PluginSpec(id="in_process", app="in_process",
                                                                          tiles=(_tile("Frame TV"),)), data={}),
                         "Frame TV")
        self.assertEqual(names.app_name("cams", manifest=MANIFEST, data={}), "Cameras")
        self.assertEqual(names.app_name("cams", manifest={"name": "Cams app"}, data={}), "Cams app")

    def test_the_id_only_when_nothing_else(self):
        self.assertEqual(names.app_name("sunpeaks_events", data={}), "Sunpeaks Events")
        self.assertEqual(names.app_name("sunpeaks_events", manifest={"name": "sunpeaks_events"}, data={}),
                         "Sunpeaks Events")  # a manifest "name" that is just the id is not a name
        self.assertEqual(names.readable_id("bdh-x"), "Bdh X")
        with _snapshot(None):
            self.assertEqual(names.app_name("rheem_hpwh"), "Rheem Hpwh")
        with _snapshot(DATA):
            self.assertEqual(names.app_name("rheem_hpwh"), "Rheem Water Heater")

    def test_bad_names_are_skipped(self):
        for bad in ("", "   ", None, 7, "x" * 61, "Tab\tname", "Bell\x07"):
            data = {"apps": {"a_b": {"name": bad}}}
            self.assertEqual(names.app_name("a_b", data=data), "A B", repr(bad))
        self.assertEqual(names.app_name("a_b", data={"apps": {"a_b": {"name": "  Spaced   out "}}}), "Spaced out")

    def test_a_broken_catalog_never_breaks_a_label(self):
        with patch.object(catalog, "snapshot", side_effect=RuntimeError("boom")):
            self.assertEqual(names.app_name("sunpeaks_events"), "Sunpeaks Events")
        self.assertEqual(names.app_name("x", data={"apps": "nope"}), "X")
        self.assertEqual(names.app_name("x", data={"apps": {"x": "nope"}}), "X")

    def test_names_are_plain_text(self):
        # The helper never escapes or marks safe: templates and JS escape it as text.
        data = {"apps": {"x": {"name": 'Tom & "Jerry" <b>'}}}
        self.assertEqual(names.app_name("x", data=data), 'Tom & "Jerry" <b>')


class FixtureTests(SimpleTestCase):
    """The kinds of app the reviewer listed, each named by the catalog."""

    def test_a_tile_less_quick_action_app(self):
        spec = PluginSpec(id="sunpeaks_events", app="sunpeaks_events")  # shortcuts only, no tiles
        with _snapshot(DATA):
            self.assertEqual(quick.app_label(spec), "Sun Peaks Events")
        with _snapshot(None):
            self.assertEqual(quick.app_label(spec), "Sunpeaks Events")

    def test_a_provider(self):
        spec = PluginSpec(id="petkit", app="petkit", provides={})
        with _snapshot(DATA):
            self.assertEqual(provides.app_label(spec), "PetKit")

    def test_a_headless_connector(self):
        from appliances.views import _install_name

        install = AppInstall(app_id="rheem_hpwh", manifest={"kind": "connector", "tiles": []})
        with _snapshot(DATA):
            self.assertEqual(names.install_name(install), "Rheem Water Heater")
            self.assertEqual(_install_name(install), "Rheem Water Heater")
            out = Template("{% load broker_tags %}{{ i|app_name }}/{{ id|app_name }}").render(
                Context({"i": install, "id": "rheem_hpwh"}))
        self.assertEqual(out, "Rheem Water Heater/Rheem Water Heater")

    def test_missing_spec_and_catalog(self):
        from hub_settings.phone import _app_title

        with _snapshot(None), patch("hub.modes.plugins", side_effect=RuntimeError("not ready")):
            self.assertEqual(names.name_for("vacation_mode"), "Vacation Mode")
            self.assertEqual(_app_title("vacation_mode"), "Vacation Mode")
            self.assertEqual(names.install_name(AppInstall(app_id="new_app", manifest=None)), "New App")
            self.assertEqual(names.app_icon("new_app"), "")

    def test_the_starting_page(self):
        install = AppInstall(app_id="sunpeaks_events", manifest={})
        with _snapshot({"apps": {"sunpeaks_events": {"name": 'Events & <script>"x"'}}}):
            page = starting.page(names.install_name(install), 5)
        self.assertIn("Events &amp; &lt;script&gt;&quot;x&quot;", page)
        self.assertNotIn("<script>\"x\"", page)

    def test_the_filter_escapes_in_text_and_attributes(self):
        with _snapshot({"apps": {"x": {"name": 'A & "B" <i>'}}}):
            out = Template('{% load broker_tags %}<b title="{{ id|app_name }}">{{ id|app_name }}</b>').render(
                Context({"id": "x"}))
        self.assertEqual(out, '<b title="A &amp; &quot;B&quot; &lt;i&gt;">A &amp; &quot;B&quot; &lt;i&gt;</b>')


class IconTests(SimpleTestCase):
    def test_a_spec_icon_is_used_as_resolved(self):
        # Already resolved by the spec (a static path, or a container app's hub URL): never re-normalised.
        for icon in ("wifi/hub/icon.svg", "/apps/cams/_raw/static/cams/icon.png"):
            spec = PluginSpec(id="cams", app="cams", tiles=(_tile(icon=icon),))
            self.assertEqual(names.app_icon("cams", spec=spec, data=DATA), icon)

    def test_a_manifest_icon_is_normalised_like_remote_tiles(self):
        expected = remote._tiles("cams", MANIFEST)[0].icon
        self.assertEqual(names.app_icon("cams", manifest=MANIFEST, data={}), expected)
        self.assertEqual(expected, remote.static_url("cams", "cams/icon.png"))

    def test_a_valid_catalog_icon(self):
        self.assertEqual(names.app_icon("sunpeaks_events", data=DATA), ICON)
        legacy = ICON.replace("/blackdiamondhub/", "/blackdiamondlodge/")
        entry = {**DATA["apps"]["sunpeaks_events"], "icon": legacy}
        self.assertEqual(names.catalog_icon("sunpeaks_events", entry), legacy)

    def test_rejected_catalog_icons(self):
        repo = "blackdiamondhub/bdh-app-sunpeaks-events"
        base = "https://raw.githubusercontent.com/blackdiamondhub/bdh-app-sunpeaks-events/v1/x/hub/icon.svg"
        for bad in (
            base.replace("https:", "http:"),
            base.replace("raw.githubusercontent.com", "evil.example"),
            base.replace("/blackdiamondhub/", "/someone/"),
            base.replace("bdh-app-sunpeaks-events", "bdh-app-other"),
            base + "?x=1", base + "#x", base.replace("icon.svg", "icon.png"),
            base.replace("/x/", "/../"), base.replace("/x/", "//"),
            "javascript:alert(1)", "data:image/svg+xml,<svg/>", "/static/x.svg", "", None, 3,
            "https://raw.githubusercontent.com/blackdiamondhub/bdh-app-sunpeaks-events/icon.svg",
        ):
            self.assertEqual(names.catalog_icon("sunpeaks_events", {"repo": repo, "icon": bad}), "", repr(bad))
        self.assertEqual(names.catalog_icon("x", {"icon": base}), "")  # no repo to check against

    def test_no_icon_anywhere(self):
        self.assertEqual(names.app_icon("rheem_hpwh", data=DATA), "")
        self.assertEqual(names.app_icon("rheem_hpwh", manifest={"tiles": [{"title": "T"}]}, data=DATA), "")


class NameForTests(SimpleTestCase):
    """``name_for`` (an id and nothing else): the catalog first, specs only on a miss."""

    def test_a_catalog_hit_never_loads_specs(self):
        with patch.object(names, "_spec") as spec_loader, patch("hub.modes.plugins") as plugins:
            self.assertEqual(names.name_for("rheem_hpwh", data=DATA), "Rheem Water Heater")
            with _snapshot(DATA):
                self.assertEqual(names.name_for("sunpeaks_events"), "Sun Peaks Events")
        spec_loader.assert_not_called()
        plugins.assert_not_called()

    def test_a_miss_falls_back_to_the_running_spec(self):
        spec = PluginSpec(id="lift_status", app="lift_status", tiles=(_tile("Lift Status"),))
        with patch.object(names, "_spec", return_value=spec) as spec_loader:
            self.assertEqual(names.name_for("lift_status", data=DATA), "Lift Status")  # catalog name is ""
            self.assertEqual(names.name_for("frame_tv", data={}), "Lift Status")
        self.assertEqual(spec_loader.call_count, 2)


SKIPPED_FIRST = {"id": "x", "tiles": [
    {"title": "Bad route", "url": "//evil.example/", "url_name": "a", "icon": "x/bad.svg", "section": "lodge"},
    {"title": "No section", "url": "/x/a/", "url_name": "b", "icon": "x/nosec.svg", "section": "nowhere"},
    {"title": "", "url": "/x/c/", "url_name": "c", "icon": "x/untitled.svg", "section": "lodge"},
    "not a tile",
    {"title": "Good", "url": "/x/", "url_name": "d", "icon": "x/good.svg", "section": "lodge"},
]}


class TileSelectionTests(SimpleTestCase):
    """The tile a name or icon falls back to is one the hub would show (``remote._tiles``)."""

    def test_skipped_tiles_are_passed_over(self):
        manifest = dict(SKIPPED_FIRST, tiles=[t for t in SKIPPED_FIRST["tiles"] if isinstance(t, dict)])
        self.assertEqual(names.app_name("x", manifest=manifest, data={}), "Good")
        self.assertEqual(names.app_icon("x", manifest=manifest, data={}), remote.static_url("x", "x/good.svg"))

    def test_a_malformed_manifest_is_no_tile(self):
        self.assertEqual(names.app_name("x", manifest=SKIPPED_FIRST, data={}), "X")
        self.assertEqual(names.app_icon("x", manifest={"tiles": "nope"}, data={}), "")

    def test_an_iconless_tile_falls_through_to_the_catalog_icon(self):
        manifest = {"tiles": [{"title": "Events", "url": "/sunpeaks_events/", "url_name": "a", "icon": "",
                               "section": "lodge"}]}
        self.assertEqual(names.app_icon("sunpeaks_events", manifest=manifest, data=DATA), ICON)


class SnapshotTests(CatalogTestCase):
    """Naming reads the snapshot: it never fetches, and never waits for a refresh."""

    def block_next_fetch(self):
        gate, started = threading.Event(), threading.Event()
        real = self.serve

        def slow(request):
            started.set()
            gate.wait(10)
            return real(request)

        patcher = patch.object(catalog, "transport", httpx.MockTransport(slow))
        patcher.start()
        self.addCleanup(patcher.stop)
        thread = threading.Thread(target=lambda: catalog.refresh(force=True), daemon=True)
        self.addCleanup(lambda: (gate.set(), thread.join(10)))
        thread.start()
        self.assertTrue(started.wait(5))
        self.assertTrue(catalog._lock.locked())
        return gate, thread

    def test_never_waits_for_a_refresh_in_flight(self):
        catalog.refresh()
        gate, thread = self.block_next_fetch()
        t0 = time.monotonic()
        self.assertEqual(catalog.snapshot()["apps"]["hello"]["name"], "Hello")
        self.assertEqual(names.name_for("hello"), "Hello")
        self.assertEqual(names.install_name(AppInstall(app_id="hello", manifest={})), "Hello")
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(thread.is_alive())  # still fetching
        gate.set()
        thread.join(5)

    def test_cold_and_in_flight_falls_back_without_waiting(self):
        catalog.reset()
        gate, thread = self.block_next_fetch()
        t0 = time.monotonic()
        self.assertIsNone(catalog.snapshot())
        self.assertEqual(names.name_for("hello"), "Hello")  # readable id: nothing cached yet
        self.assertLess(time.monotonic() - t0, 0.5)
        gate.set()
        thread.join(5)
        self.assertEqual(catalog.snapshot()["apps"]["hello"]["name"], "Hello")

    def test_never_fetches(self):
        self.assertIsNone(catalog.snapshot())
        self.assertEqual(names.name_for("hello"), "Hello")
        self.assertEqual(self.fetches, [])

    def test_reads_a_copy_another_process_saved(self):
        catalog.refresh()
        self.served = catalog_data(version())
        self.served["apps"]["hello"]["name"] = "Hello There"
        catalog.refresh(force=True)
        catalog.reset()
        self.assertEqual(names.name_for("hello"), "Hello There")  # loaded from disk, no fetch
        self.assertEqual(len(self.fetches), 2)

    def test_the_stores_cold_fetch_is_separate(self):
        # The Store (get_cached) may block on its very first fetch; naming never does.
        catalog.reset()
        data, _thread = catalog.get_cached()
        self.assertEqual(data["apps"]["hello"]["name"], "Hello")
        self.assertEqual(len(self.fetches), 1)


class TileCasingTests(SimpleTestCase):
    """A catalog rename must not leave a tile in the old casing (hub_smoke reports it)."""

    def spec(self, *titles):
        return PluginSpec(id="petkit", app="petkit", tiles=tuple(
            Tile(title=t, url_name="hub_settings_location", icon="petkit/hub/icon.svg", section="more")
            for t in titles))

    def test_drift_is_reported(self):
        data = {"apps": {"petkit": {"name": "PetKit"}}}
        problems = names.tile_casing_problems(self.spec("Petkit", "Litter box"), data)
        self.assertEqual(problems, ["petkit: tile title 'Petkit' spells the catalog name 'PetKit' differently"])
        self.assertEqual(names.tile_casing_problems(self.spec("PetKit", "Petkit feeder"), data), [])

    def test_nothing_to_compare(self):
        self.assertEqual(names.tile_casing_problems(self.spec("Petkit"), {"apps": {}}), [])
        self.assertEqual(names.tile_casing_problems(self.spec("Petkit"), {"apps": {"petkit": {"name": ""}}}), [])
        self.assertEqual(names.tile_casing_problems(self.spec(), {"apps": {"petkit": {"name": "PetKit"}}}), [])
