"""M8a-1 review r1 on (a)–(c): the fixes to ``appliances.view`` and guest sharing, each with its class test.

- H1: a connector's appliance data is shared only by its own opt-in (install pk + verified publisher),
  never by its pages being on the guest list; not inherited by a reinstall, a publisher change or a rebind;
- H2: the app itself, while capped, gets exactly the guest-safe projection (``role`` still ``"app"``);
- M3: the caller's install, token, session and admin are read in the view's snapshot;
- M4: a pending command's receipt goes only to the install and generation that submitted it;
- M5: link states are asked once, before the snapshot, with one deadline for the lot;
- L7: a hub incident with one unreadable live child disappears; the readable appliance's own stays.
"""
import asyncio
import dataclasses
import threading
import time
from unittest import mock

from django.contrib.sessions.models import Session
from django.utils import timezone

from appliances import bindings
from appliances.control import access, epoch, policy, view
from appliances.models import OPEN, Appliance, Binding, CurrentValue, Incident
from broker import visitor
from broker.models import AppInstall
from broker.tests.base import make_install, manifest
from hub import guest_access
from hub_settings.models import GuestShares

from .base import TYPE, appliance
from .test_app_view import ViewBase
from .test_consumer import CONTROL, READ, consumer_install, data_shared, guest_mode, rotate, session_for, set_shares
from .test_control import IMAGE, approve

#: Keys the guest-safe projection may carry, per appliance and per control.
GUEST_KEYS = {"key", "type", "name", "verdict", "guest_headline", "values", "sensor_defs", "incident_counts",
              "connector", "source", "guest_shared", "history_access", "extends", "control_state", "controls"}
GUEST_CONTROL_KEYS = {"label", "type", "kind", "unit", "guest", "current", "min", "max", "step", "grid",
                      "values", "dynamic", "pending"}


def other_connector(app_id="other_conn", trusted=True):
    m = manifest(id=app_id, name="Other", kind="connector", appliance_types=[TYPE], tiles=[], hooks=[],
                 settings=[], settings_pages=[], permissions=["appliances.report"])
    kw = dict(runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(), manifest_image=IMAGE,
              admitted_image=IMAGE, publisher="blackdiamondhub") if trusted else {}
    return make_install(app_id, manifest=m, requested=["appliances.report"], **kw)


def rebind(a, to):
    """The heater's binding moved to connector ``to`` (as the reconnect paths do: end, then a new one)."""
    old = Binding.objects.get(appliance=a, until__isnull=True)
    Binding.objects.filter(pk=old.pk).update(until=timezone.now())
    Binding.objects.create(appliance=a, install=to, app_id=to.app_id, publisher=bindings.trusted_publisher(to),
                           image=to.manifest_image or "", contract=a.type, sources=old.sources,
                           spec_digest=old.spec_digest, since=timezone.now(), approval=old.approval)
    epoch.bump(a.pk)


class GuestBase(ViewBase):
    def setUp(self):
        super().setUp()
        self.gsk = session_for(None)

    def guest(self, **payload):
        return {"ticket": self.read_ticket(sk=self.gsk, user=None), "vid": visitor.vid(self.gsk), **payload}

    def keys(self, result):
        return [a["key"] for a in result["appliances"]]


class GuestOptInTests(GuestBase):
    """H1: the two opt-ins are independent; the data one is bound to the install and its publisher."""

    def test_the_connectors_pages_shared_share_none_of_its_data(self):
        set_shares(["home_appliances", "rheem_hpwh"])
        self.assertEqual(self.keys(self.ok("view", {})), [])
        self.assertEqual(self.keys(self.ok("view", self.guest())), [])
        self.assertEqual(self.ok("view", self.as_admin())["appliances"][0]["guest_shared"], False)

    def test_the_data_opt_in_alone_shares_the_data(self):
        set_shares(["home_appliances"], [self.install])
        self.assertEqual(self.keys(self.ok("view", self.guest())), ["heater"])
        self.assertEqual(self.keys(self.ok("view", {})), ["heater"])
        self.assertTrue(self.ok("view", self.as_admin())["appliances"][0]["guest_shared"])

    def test_the_data_opt_in_doesnt_put_anything_on_the_guest_list(self):
        """It never makes the app or the connector guest-usable: the app is uncapped and sees everything."""
        set_shares([], [self.install])
        res = self.ok("view", {})
        self.assertEqual(self.keys(res), ["heater"])
        self.assertIn("headline", res["appliances"][0])
        self.assertFalse(access.capped("rheem_hpwh", access.shared_list()))

    def test_a_former_installs_entry_never_covers_a_reinstall(self):
        GuestShares.objects.update_or_create(pk=1, defaults={
            "apps": ["home_appliances"], "appliance_connectors": [[self.install.pk + 1000, "blackdiamondhub"]]})
        self.assertEqual(self.keys(self.ok("view", self.guest())), [])

    def test_a_publisher_change_unshares(self):
        set_shares(["home_appliances"], [self.install])
        AppInstall.objects.filter(pk=self.install.pk).update(publisher="someone-else")
        self.assertEqual(self.keys(self.ok("view", self.guest())), [])

    def test_a_build_the_hub_cant_vouch_for_unshares(self):
        set_shares(["home_appliances"], [self.install])
        AppInstall.objects.filter(pk=self.install.pk).update(admitted_image=IMAGE.replace("@sha256:", "@sha256:0"))
        self.assertEqual(self.keys(self.ok("view", self.guest())), [])

    def test_a_rebind_to_another_connector_unshares(self):
        set_shares(["home_appliances"], [self.install])
        rebind(self.heater, other_connector())
        self.assertEqual(self.keys(self.ok("view", self.guest())), [])

    def test_malformed_entries_share_nothing(self):
        for raw in ([[self.install.pk, ""]], [[str(self.install.pk), "blackdiamondhub"]], [[True, "x"]],
                    [self.install.pk], "not json", {"a": 1}, None):
            with self.subTest(raw=raw):
                self.assertEqual(access.parse_connectors(raw), frozenset())
        self.assertEqual(access.Shares({"a"}).connectors, frozenset())
        self.assertFalse(access.guest_target(self.heater, frozenset({"rheem_hpwh"})), "a plain set fails closed")

    def test_policy_guest_ok_reads_the_data_opt_in(self):
        rows = access.lock_installs({self.app.pk, self.install.pk})
        target = {**rows[self.install.pk], "enabled": True}
        with mock.patch.object(guest_access, "row_guest_can_use", return_value=True), \
                mock.patch.object(access, "GUEST_CONTROL_FORBIDDEN", frozenset()):
            self.assertFalse(policy.guest_ok(rows[self.app.pk], target, self.heater,
                                             data_shared(apps={"home_appliances", "rheem_hpwh"}), {}))
            self.assertTrue(policy.guest_ok(rows[self.app.pk], target, self.heater,
                                            data_shared(self.install, apps={"home_appliances"}), {}))


class ShareConnectorTests(GuestBase):
    """H1: the one writer of the data opt-in."""

    def test_on_and_off_bump_the_revision_and_the_epochs(self):
        before_rev = GuestShares.objects.filter(pk=1).values_list("revision", flat=True).first() or 0
        before = epoch.current(self.heater.pk)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(guest_access.share_connector(self.install.pk, True, by="stefan"))
        row = GuestShares.objects.get(pk=1)
        self.assertEqual(row.appliance_connectors, [[self.install.pk, "blackdiamondhub"]])
        self.assertEqual(row.revision, before_rev + 1)
        self.assertNotEqual(epoch.current(self.heater.pk), before)
        self.assertFalse(guest_access.share_connector(self.install.pk, True, by="stefan"), "no change")
        self.assertTrue(guest_access.share_connector(self.install.pk, False, by="stefan"))
        self.assertEqual(GuestShares.objects.get(pk=1).appliance_connectors, [])

    def test_a_connector_the_hub_cant_vouch_for_is_not_eligible(self):
        untrusted = other_connector("loose_conn", trusted=False)
        with self.assertRaises(guest_access.NotEligible):
            guest_access.share_connector(untrusted.pk, True, by="stefan")
        self.assertFalse(GuestShares.objects.filter(pk=1).exclude(appliance_connectors=None)
                         .exclude(appliance_connectors=[]).exists())

    def test_the_pages_writer_never_touches_the_data_opt_in(self):
        guest_access.share_connector(self.install.pk, True, by="stefan")
        row = GuestShares.objects.get(pk=1)
        guest_access.save_all([], expected_revision=row.revision, by="stefan")
        self.assertEqual(GuestShares.objects.get(pk=1).appliance_connectors, [[self.install.pk, "blackdiamondhub"]])


class ProjectionClassTests(GuestBase):
    """H2: the guest-safe projection is one thing, whoever gets it; admins get the full one."""

    def setUp(self):
        super().setUp()
        guest_mode(self)  # a guest-allowed control exists, so the control projection is compared too
        Incident.objects.create(appliance=self.heater, family="fault", severity="problem", state=OPEN,
                                headline="E12: call Bob", text="18 A", opened_at=timezone.now())
        set_shares(["home_appliances"], [self.install])

    def shape(self, res):
        d = res["appliances"][0]
        return set(d), {n: set(c) for n, c in (d.get("controls") or {}).items()}, res["hub_incidents"]

    def test_ticketless_capped_equals_guest_read_and_guest_status(self):
        ticketless = self.ok("view", {})
        guest_read = self.ok("view", self.guest())
        guest_status = self.ok("view", {"ticket": self.status_ticket("guest")})
        admin_read = self.ok("view", self.as_admin())
        admin_status = self.ok("view", {"ticket": self.status_ticket("admin")})
        self.assertIn("mode", guest_read["appliances"][0]["controls"], "the control projection is compared")
        self.assertEqual((ticketless["role"], guest_read["role"], guest_status["role"]), ("app", "guest", "guest"))
        safe = self.shape(ticketless)
        self.assertEqual(safe, self.shape(guest_read))
        self.assertEqual(safe, self.shape(guest_status))
        keys, ctl, hub = safe
        self.assertLessEqual(keys, GUEST_KEYS)
        for c in ctl.values():
            self.assertLessEqual(c, GUEST_CONTROL_KEYS)
        self.assertEqual(hub, [])
        self.assertNotIn("Bob", str(ticketless))
        for res in (admin_read, admin_status):
            d = res["appliances"][0]
            self.assertIn("headline", d)
            self.assertIn("incidents", d)
            self.assertIn("soft", d["controls"]["mode"])

    def test_an_uncapped_app_gets_the_full_projection(self):
        set_shares([], [self.install])
        d = self.ok("view", {})["appliances"][0]
        self.assertIn("headline", d)
        self.assertIn("incidents", d)


class SnapshotReadTests(GuestBase):
    """M3: what changed after the broker read the caller, before the snapshot, is what the view sees.
    (The committed-in-another-connection versions are in ``test_consumer_races.ViewSnapshotRaceTests``.)"""

    def run_with(self, change, payload=None):
        with mock.patch.object(view, "_before_snapshot", change):
            return self.call("view", payload if payload is not None else {})

    def test_a_revoked_grant(self):
        resp = self.run_with(lambda: AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[]))
        self.assertEqual(resp.json()["result"]["appliances"], [])

    def test_a_disabled_install(self):
        resp = self.run_with(lambda: AppInstall.objects.filter(pk=self.app.pk).update(enabled=False))
        self.assertEqual(resp.json()["error"]["code"], "not_found")

    def test_a_rotated_token(self):
        resp = self.run_with(lambda: rotate(self.app, pending=False))
        self.assertEqual(resp.json()["error"]["code"], "not_found")

    def test_a_signed_out_session(self):
        payload = self.as_admin()
        resp = self.run_with(lambda: Session.objects.filter(session_key=self.sk).delete(), payload)
        self.assertEqual(resp.json()["error"]["code"], "bad_ticket")

    def test_a_demoted_admin(self):
        payload = self.as_admin()
        resp = self.run_with(lambda: type(self.admin).objects.filter(pk=self.admin.pk).update(is_staff=False),
                             payload)
        self.assertEqual(resp.json()["error"]["code"], "bad_ticket")

    def test_an_unshare(self):
        set_shares(["home_appliances"], [self.install])
        payload = self.guest()
        resp = self.run_with(lambda: guest_access.share_connector(self.install.pk, False, by="t"), payload)
        self.assertEqual(resp.json()["result"]["appliances"], [])

    def test_units_and_time_zone_are_read_after_the_rev(self):
        from bdh_sdk import units

        from appliances import rules

        order = []
        real_units, real_tz = units.units, rules._local_tz
        with mock.patch.object(view, "_before_snapshot", lambda: order.append("before")), \
                mock.patch.object(view, "_after_rev", lambda: order.append("rev")), \
                mock.patch.object(units, "units", side_effect=lambda *a, **k: order.append("units") or real_units()), \
                mock.patch.object(rules, "_local_tz", side_effect=lambda: order.append("tz") or real_tz()):
            self.ok("view", {})
        rev_at = order.index("rev")
        self.assertLess(order.index("before"), rev_at)
        self.assertGreater(len(order) - 1 - order[::-1].index("units"), rev_at)
        self.assertGreater(len(order) - 1 - order[::-1].index("tz"), rev_at)


class ReceiptTests(GuestBase):
    """M4: two installs with the same control grant; only the submitter gets the receipt."""

    def setUp(self):
        super().setUp()
        self.other = consumer_install("other_dash", perms=(READ, CONTROL))
        self.res = self.command(install=self.app)  # "home_appliances" holds the control grant too

    def pending(self, result):
        return result["appliances"][0]["controls"]["mode"]["pending"]

    def test_the_submitter_sees_its_receipt_another_install_sees_only_the_state(self):
        mine = self.pending(self.ok("view", {}))
        self.assertEqual((mine["command_id"], mine["value"]), (self.res["command_id"], "eco"))
        theirs = self.pending(self.ok("view", {}, self.other))
        self.assertEqual(theirs, {"state": mine["state"]})

    def test_a_new_generation_of_the_submitter_doesnt_get_it(self):
        rotate(self.app, pending=False)
        self.assertEqual(set(self.pending(self.ok("view", {}))), {"state"})

    def test_a_guest_who_may_control_sees_only_the_state(self):
        guest_mode(self)
        set_shares(["home_appliances"], [self.install])
        got = self.pending(self.ok("view", self.guest()))
        capped = self.pending(self.ok("view", {}))
        self.assertEqual(set(got), {"state"})
        self.assertEqual(set(capped), {"state"}, "the submitter itself, while capped, is guest-safe")


class _StalledRunner:
    """A runner whose loop is alive but whose ``command_info`` never answers in time."""

    def __init__(self, release, calls):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.release, self.calls = release, calls

    def command_info(self, role):
        self.calls.append(("runner", threading.get_ident()))
        self.release.wait(10)
        return None, None, None

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


class LinkDeadlineTests(GuestBase):
    """M5: a list of appliances with stalled runners answers within one deadline, asked before the snapshot."""

    def setUp(self):
        super().setUp()
        from .base import approved_mapping
        from .test_control import CTRL_ROLES, CTRL_SPEC

        every = [self.heater]
        for n in (2, 3, 4):
            a = appliance(self.install, key=f"heater{n}", name=f"Heater {n}")
            approved_mapping(a, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
            approve(a, self.admin)
            every.append(a)
        for a in every:  # a reading each, so every section gets as far as its link
            CurrentValue.objects.update_or_create(appliance=a, sensor="mode_setting",
                                                  defaults={"value": "eco", "observed_at": timezone.now(),
                                                            "source": "esphome"})
        self.release = threading.Event()
        self.order = []
        self.runners = {}

        def runner_for(pk):
            if pk not in self.runners:
                self.runners[pk] = _StalledRunner(self.release, self.order)
            return self.runners[pk]

        p = mock.patch("appliances.worker.runner_for", side_effect=runner_for)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._close)

    def _close(self):
        self.release.set()
        for r in self.runners.values():
            r.close()

    def test_one_deadline_for_the_lot_and_nothing_inside_the_snapshot(self):
        from appliances.control import ui

        real_stay = ui.stay_text
        stays = []
        with mock.patch.object(view, "_before_snapshot", lambda: self.order.append(("before",))), \
                mock.patch.object(view, "_after_rev", lambda: self.order.append(("rev",))), \
                mock.patch.object(ui, "stay_text", side_effect=lambda now: stays.append(len(self.order)) or
                                  real_stay(now)):
            started = time.monotonic()
            res = self.ok("view", {})
            took = time.monotonic() - started
        self.assertLess(took, 2.5, "serial waits would take a second per appliance")
        self.assertEqual(len(self.runners), 4)
        before = self.order.index(("before",))
        self.assertTrue(all(i < before for i, e in enumerate(self.order) if e[0] == "runner"), self.order)
        self.assertEqual(len(stays), 1)
        self.assertLessEqual(stays[0], before)
        for d in res["appliances"]:
            with self.subTest(key=d["key"]):
                self.assertEqual(d["control_state"], ui.NO_LINK)

    def test_an_install_that_cant_command_asks_nothing(self):
        reader = consumer_install("reader", perms=(READ,))
        self.ok("view", {}, reader)
        self.assertEqual(self.runners, {})


class MixedIncidentTests(ViewBase):
    """L7: a hub incident whose live children aren't all readable disappears; a permitted appliance's own
    incident stays. The caller is the ``rheem_hpwh`` connector: it reads its own appliance, not another
    connector's."""

    def test_exactly_one_unreadable_live_child(self):
        other = other_connector()
        second = appliance(other, key="heater2", name="Second heater")
        parent = Incident.objects.create(appliance=None, family="power", source_key="mains", severity="problem",
                                         state=OPEN, headline="Power", opened_at=timezone.now())
        own_child = Incident.objects.create(appliance=self.heater, parent=parent, family="offline",
                                            severity="problem", state=OPEN, headline="Offline",
                                            opened_at=timezone.now())
        Incident.objects.create(appliance=second, parent=parent, family="offline", severity="problem", state=OPEN,
                                headline="Offline", opened_at=timezone.now())
        own = Incident.objects.create(appliance=self.heater, family="fault", severity="check", state=OPEN,
                                      headline="Own", opened_at=timezone.now())
        res = self.ok("view", {}, self.install)
        self.assertEqual([a["key"] for a in res["appliances"]], ["heater"])
        self.assertEqual(res["hub_incidents"], [])
        self.assertEqual({i["id"] for i in res["appliances"][0]["incidents"]}, {own.pk, own_child.pk})
        everyone = self.ok("view", {})  # the Appliances app reads both: the parent is shown
        self.assertEqual([h["id"] for h in everyone["hub_incidents"]], [parent.pk])


del Appliance, dataclasses
