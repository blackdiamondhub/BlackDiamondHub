"""M8a-1 (c): ``appliances.view`` (plan §2.2), the Appliances app's one projection.

- who is asking (no ticket, a read ticket, a status ticket) and what each gets; ``detail`` only for an admin
  read ticket; any ticket that doesn't stand is ``bad_ticket``;
- a ticket never adds a grant; the guest projection (no headline, no incident text, no water-heater control);
- History access per grant, incident visibility, static and dynamic enum values, extension sensors;
- the snapshot: ``rev`` is read before anything it covers.
"""
import dataclasses
from datetime import timedelta
from unittest import mock

from django.contrib.sessions.models import Session
from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from appliances.control import view
from appliances.models import OPEN, RESOLVED, CurrentValue, Incident, ViewRev
from broker import tickets, visitor
from hub_settings.models import GuestShares

from .test_consumer import CONTROL, HISTORY, READ, ConsumerBase, consumer_install, session_for, set_shares


class ViewBase(ConsumerBase):
    def setUp(self):
        super().setUp()
        self.app = consumer_install("home_appliances", perms=(READ, HISTORY, CONTROL))
        CurrentValue.objects.update_or_create(appliance=self.heater, sensor="upper_tank_temp",
                                              defaults={"value": 51.5, "observed_at": timezone.now(),
                                                        "source": "esphome"})

    def read_ticket(self, sk=None, user="admin", install=None, vid=None):
        install = install or self.app
        install.refresh_from_db()
        sk = sk or self.sk
        user = self.admin if user == "admin" else user
        return tickets.mint_read(app_id=install.app_id, install_pk=install.pk, generation=install.generation,
                                 session_key=sk, user_id=getattr(user, "pk", None),
                                 principal_class="admin" if user is not None else "guest",
                                 vid=visitor.vid(sk) if vid is None else vid)

    def status_ticket(self, cls="admin", install=None):
        install = install or self.app
        install.refresh_from_db()
        return tickets.mint_status(app_id=install.app_id, install_pk=install.pk, generation=install.generation,
                                   principal_class=cls)

    def as_admin(self, **payload):
        return {"ticket": self.read_ticket(), "vid": visitor.vid(self.sk), **payload}

    def card(self, result, key="heater"):
        return next(a for a in result["appliances"] if a["key"] == key)


class RegisteredTests(ViewBase):
    def test_registered_rate_limited_and_not_audited(self):
        from broker import ratelimit, rpc

        self.assertIn("appliances.view", rpc.OPS)
        self.assertIn("appliances.view", ratelimit.SLOW)
        self.assertNotIn("appliances.view", rpc.AUDITED)

    def test_every_new_error_code_has_a_status(self):
        from broker import rpc

        for code in ("bad_ticket", "not_admitted"):
            self.assertEqual(rpc.OpError.STATUS[code], 403)

    def test_bad_shapes_are_invalid(self):
        for payload in ({"detail": "yes"}, {"ticket": 5}, {"key": "Not A Key!"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.error("view", payload)[1]["code"], "invalid")


class AppItselfTests(ViewBase):
    def test_no_ticket_is_the_app_itself(self):
        res = self.ok("view", {})
        self.assertEqual((res["role"], res["units"] in ("metric", "imperial")), ("app", True))
        self.assertIsInstance(res["rev"], int)
        self.assertTrue(res["tz"])
        self.assertEqual(res["found"], [])
        d = self.card(res)
        self.assertEqual((d["type"], d["name"], d["connector"]["state"]), ("water_heater/1", "Water heater", "bound"))
        self.assertEqual(d["values"]["upper_tank_temp"]["value"], 51.5)
        self.assertEqual(d["values"]["upper_tank_temp"]["unit"], "°C")
        self.assertEqual(d["sensor_defs"], {})  # a base type: the app knows its sensors
        self.assertNotIn("identity", d)

    def test_the_rev_is_the_stored_one(self):
        ViewRev.objects.update_or_create(pk=1, defaults={"rev": 41})
        self.assertEqual(self.ok("view", {})["rev"], 41)

    def test_mode_values_in_the_hub_order_with_eco_named_eco(self):
        d = self.card(self.ok("view", {}))
        mode = d["controls"]["mode"]
        self.assertEqual([v["id"] for v in mode["values"]], ["eco", "heat_pump", "high_demand", "electric", "off"])
        self.assertEqual(mode["values"][0]["label"], "Eco")
        self.assertTrue(all(v.get("description") for v in mode["values"]))
        self.assertFalse(mode["guest"])
        for field in ("soft", "budget", "cap", "next_allowed_at", "pending", "current"):
            self.assertIn(field, mode)

    def test_a_grant_is_needed_for_each_part(self):
        reader = consumer_install("reader", perms=(READ,))
        d = self.card(self.ok("view", {}, reader))
        self.assertFalse(d["history_access"])
        self.assertNotIn("controls", d)
        self.assertTrue(self.card(self.ok("view", {}))["history_access"])
        nothing = consumer_install("nothing", perms=("alerts",))
        self.assertEqual(self.ok("view", {}, nothing)["appliances"], [])
        self.assertEqual(self.error("view", {"key": "heater"}, nothing)[1]["code"], "not_found")
        self.assertEqual(self.error("view", {"key": "heater"}, nothing),
                         self.error("view", {"key": "nope"}, nothing))

    def test_a_key_narrows_to_one(self):
        res = self.ok("view", {"key": "heater"})
        self.assertEqual([a["key"] for a in res["appliances"]], ["heater"])
        self.assertEqual(res["hub_incidents"], [])

    def test_detail_needs_an_admin_read_ticket(self):
        for payload in ({"detail": True}, {"detail": True, "ticket": self.status_ticket("admin")}):
            with self.subTest(ticket="ticket" in payload):
                status, err = self.error("view", payload)
                self.assertEqual((status, err["code"]), (403, "not_admitted"))


class TicketTests(ViewBase):
    def test_an_admin_read_ticket_gets_detail(self):
        from appliances.models import Appliance

        Appliance.objects.filter(pk=self.heater.pk).update(
            identity={"brand": "Rheem", "serial": "Q123456789"},
            recent_events=[{"kind": "fault", "at": 1700000000, "payload": {"code": "E12", "who": "Bob"}},
                           {"kind": "some_new_thing", "at": "bad"}])
        res = self.ok("view", self.as_admin(detail=True))
        self.assertEqual(res["role"], "admin")
        d = self.card(res)
        rows = {r["name"]: r for r in d["identity"]}
        self.assertEqual(rows["serial"]["value"], "••••6789")
        self.assertNotIn("Q123456789", str(res))
        self.assertEqual(rows["brand"]["value"], "Rheem")
        self.assertEqual([(e["label"], e["at"], e["text"]) for e in d["recent_events"]],
                         [("Fault reported", 1700000000, ""), ("Some new thing", None, "")])
        self.assertNotIn("E12", str(res))
        self.assertNotIn("Bob", str(res))
        self.assertEqual(d["undelivered"], 0)
        self.assertEqual(d["connector_history"][0]["app_id"], "rheem_hpwh")

    def test_an_admin_status_ticket_lifts_the_cap_but_never_gives_detail(self):
        res = self.ok("view", {"ticket": self.status_ticket("admin")})
        self.assertEqual(res["role"], "admin")
        self.assertNotIn("identity", self.card(res))

    def test_tickets_that_dont_stand_are_bad_ticket(self):
        other = session_for(self.admin)
        elsewhere = consumer_install("elsewhere", perms=(READ,))
        cases = {
            "garbage": {"ticket": "nope"},
            "another session's vid": {"ticket": self.read_ticket(), "vid": visitor.vid(other)},
            "no vid": {"ticket": self.read_ticket(), "vid": None},
            "another app's ticket": {"ticket": self.read_ticket(install=elsewhere), "vid": visitor.vid(self.sk)},
            "a page ticket": {"ticket": self.mint(install=self.app), "vid": visitor.vid(self.sk)},
        }
        for name, payload in cases.items():
            with self.subTest(name):
                status, err = self.error("view", payload)
                self.assertEqual((status, err["code"]), (403, "bad_ticket"))

    def test_a_signed_out_session_is_bad_ticket(self):
        payload = self.as_admin()
        Session.objects.filter(session_key=self.sk).delete()
        self.assertEqual(self.error("view", payload)[1]["code"], "bad_ticket")

    def test_a_demoted_admin_is_bad_ticket(self):
        payload = self.as_admin()
        type(self.admin).objects.filter(pk=self.admin.pk).update(is_staff=False)
        self.assertEqual(self.error("view", payload)[1]["code"], "bad_ticket")

    def test_an_admin_ticket_never_adds_a_grant(self):
        reader = consumer_install("reader", perms=(READ,))
        ticket = self.read_ticket(install=reader)
        d = self.card(self.ok("view", {"ticket": ticket, "vid": visitor.vid(self.sk)}, reader))
        self.assertFalse(d["history_access"])
        self.assertNotIn("controls", d)


class CapTests(ViewBase):
    """A guest-usable app is capped with no ticket; an admin ticket lifts it, a guest one never does."""

    def setUp(self):
        super().setUp()
        self.gsk = session_for(None)

    def share(self, *apps):
        """Naming the connector gives both opt-ins: its pages and its appliance data."""
        set_shares(apps, [self.install] if "rheem_hpwh" in apps else ())

    def guest(self, **payload):
        return {"ticket": self.read_ticket(sk=self.gsk, user=None), "vid": visitor.vid(self.gsk), **payload}

    def test_the_app_shared_but_not_the_connector(self):
        self.share("home_appliances")
        self.assertEqual(self.ok("view", {})["appliances"], [])
        self.assertEqual(self.ok("view", self.guest())["appliances"], [])
        self.assertEqual([a["key"] for a in self.ok("view", self.as_admin())["appliances"]], ["heater"])

    def test_a_guest_sees_the_guest_projection_only(self):
        self.share("home_appliances", "rheem_hpwh")
        Incident.objects.create(appliance=self.heater, family="fault", severity="problem", state=OPEN,
                                headline="E12: call Bob at 555-0100", text="The element is drawing 18 A.",
                                howto={"title": "Reset", "steps": ["Hold"]}, opened_at=timezone.now())
        res = self.ok("view", self.guest())
        self.assertEqual((res["role"], res["hub_incidents"], res["found"]), ("guest", [], []))
        d = self.card(res)
        self.assertEqual(d["guest_headline"], view.GUEST_HEADLINES.get(d["verdict"], "Working normally."))
        self.assertEqual(d["incident_counts"], {"problem": 1})
        for hidden in ("headline", "incidents", "override", "stay", "force_text", "identity"):
            self.assertNotIn(hidden, d)
        self.assertNotIn("Bob", str(res))
        self.assertNotIn("18 A", str(res))
        self.assertEqual(self.error("view", self.guest(detail=True))[1]["code"], "not_admitted")

    def test_a_guest_never_gets_a_water_heater_control(self):
        """Even with the control guest-allowed and the connector shared (M8 ruling (a))."""
        self.share("home_appliances", "rheem_hpwh")
        from appliances.control import common

        real = common.contract_of

        def guest_ok(appliance):
            c = real(appliance)
            mode = dataclasses.replace(c.controls["mode"], guest=True, rate={"guest": "30/h", "admin": "6/h"})
            return dataclasses.replace(c, controls={**c.controls, "mode": mode})

        with mock.patch.object(view, "contract_of", guest_ok), \
                mock.patch("appliances.control.access._contract", guest_ok):
            d = self.card(self.ok("view", self.guest()))
            self.assertNotIn("controls", d)
            admin = self.card(self.ok("view", self.as_admin()))
            self.assertFalse(admin["controls"]["mode"]["guest"])

    def test_a_guest_key_outside_the_share_is_not_found(self):
        self.share("home_appliances")
        self.assertEqual(self.error("view", self.guest(key="heater"))[1]["code"], "not_found")


class IncidentTests(ViewBase):
    def make(self, appliance=None, **kw):
        kw.setdefault("family", "fault")
        kw.setdefault("severity", "problem")
        kw.setdefault("state", OPEN)
        kw.setdefault("headline", "Fault")
        kw.setdefault("opened_at", timezone.now())
        return Incident.objects.create(appliance=appliance, **kw)

    def test_a_live_incident_is_shown_with_evidence_only_with_history(self):
        self.make(self.heater, howto={"title": "Reset it", "steps": ["Hold 5 s"], "url": "https://example.test/g"},
                  evidence=[{"at": 1, "what": "x"}])
        self.make(self.heater, family="other", state=RESOLVED)
        i = self.card(self.ok("view", {}))["incidents"]
        self.assertEqual(len(i), 1)
        self.assertEqual((i[0]["title"], i[0]["steps"], i[0]["ackable"]), ("Reset it", ["Hold 5 s"], True))
        self.assertEqual(i[0]["guide"], {"title": "Reset it", "url": "https://example.test/g"})
        self.assertEqual(i[0]["evidence"], [{"at": 1, "what": "x"}])
        reader = consumer_install("reader", perms=(READ,))
        self.assertNotIn("evidence", self.card(self.ok("view", {}, reader))["incidents"][0])

    def test_a_hidden_or_acknowledged_incident_isnt_ackable(self):
        self.make(self.heater, hidden=True, hidden_by="power")
        self.assertFalse(self.card(self.ok("view", {}))["incidents"][0]["ackable"])

    def test_a_hub_incident_needs_every_live_child_readable(self):
        from .base import appliance as make_appliance

        second = make_appliance(self.install, key="heater2", name="Second heater")
        parent = self.make(None, family="power", source_key="mains")
        self.make(self.heater, parent=parent)
        child2 = self.make(second, parent=parent)
        self.assertEqual([h["id"] for h in self.ok("view", {})["hub_incidents"]], [parent.pk])
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["home_appliances"]})
        # Capped (the app is shared, the connector isn't): no child readable, so no hub incident.
        self.assertEqual(self.ok("view", {})["hub_incidents"], [])
        self.assertEqual([h["id"] for h in self.ok("view", self.as_admin())["hub_incidents"]], [parent.pk])
        GuestShares.objects.filter(pk=1).delete()
        Incident.objects.filter(pk=child2.pk).update(state=RESOLVED)
        self.make(None, family="orphan", source_key="none")  # no live children: never shown
        self.assertEqual([h["id"] for h in self.ok("view", {})["hub_incidents"]], [parent.pk])


class DescriptorTests(ViewBase):
    def test_a_dynamic_enum_with_no_description_says_so(self):
        from appliances.control import common

        real = common.contract_of

        def dynamic(appliance):
            c = real(appliance)
            return dataclasses.replace(c, controls={**c.controls,
                                                    "mode": dataclasses.replace(c.controls["mode"], values="dynamic")})

        with mock.patch.object(view, "contract_of", dynamic), mock.patch.object(view, "described", return_value=None):
            mode = self.card(self.ok("view", {}))["controls"]["mode"]
        self.assertTrue(mode["dynamic"])
        self.assertNotIn("values", mode)

    def test_a_described_dynamic_enum_puts_known_modes_first_then_the_devices_order(self):
        listed = [{"id": "vendor_boost", "label": "Boost", "description": "An hour of fast heat."},
                  {"id": "off"}, {"id": "vendor_quiet", "label": "Quiet"}, {"id": "eco", "label": "Saver"}]
        ctl = mock.Mock(values="dynamic")
        with mock.patch.object(view, "described", return_value=listed):
            got = view.enum_values(self.heater, "mode", ctl)
        self.assertEqual([v["id"] for v in got], ["eco", "off", "vendor_boost", "vendor_quiet"])
        self.assertEqual(got[0]["label"], "Saver")  # the connector's word wins
        self.assertEqual(got[1]["label"], "Off")
        self.assertEqual(got[2], {"id": "vendor_boost", "label": "Boost", "description": "An hour of fast heat."})
        self.assertEqual(got[3], {"id": "vendor_quiet", "label": "Quiet"})

    def test_a_broken_description_is_no_list_never_a_failed_view(self):
        fake = mock.Mock()
        fake.described_values.side_effect = RuntimeError("boom")
        with mock.patch.dict("sys.modules", {"appliances.registry": fake}):
            self.assertIsNone(view.described(self.heater, "mode"))

    def test_an_extension_reports_only_its_own_sensors(self):
        from bdh_sdk import appliance_contracts as contracts

        base = contracts.BASE["water_heater/1"]
        ext = contracts.Extension("acme.water_heater/1", "Acme water heater", extends="water_heater/1", owner="acme",
                                  sensors={"acme_fan_rpm": contracts.SensorDef(contracts.NUM, "rpm")})
        self.assertEqual(view.sensor_defs(ext), {"acme_fan_rpm": {"kind": contracts.NUM, "unit": "rpm"}})
        self.assertEqual(view.sensor_defs(base), {})


class SnapshotTests(ViewBase):
    def test_the_rev_is_read_before_anything_it_covers(self):
        seen = {}

        def start():
            seen["start"] = len(ctx.captured_queries)

        def barrier():
            seen["sql"] = [q["sql"] for q in ctx.captured_queries][seen["start"]:]

        # Before the snapshot only the link hints are asked (M8 r1 M5); from there, the rev comes first.
        with CaptureQueriesContext(connection) as ctx, mock.patch.object(view, "_after_rev", barrier), \
                mock.patch.object(view, "_before_snapshot", start):
            self.ok("view", {})
        table = ViewRev._meta.db_table
        before = [s for s in seen["sql"] if "appliances_" in s or table in s]
        self.assertTrue(before)
        self.assertTrue(all(table in s for s in before), before)


class IsolationTests(TransactionTestCase):
    """The outermost snapshot is REPEATABLE READ on Postgres (one view never mixes two revs)."""

    def test_the_outer_snapshot_is_repeatable_read(self):
        if connection.vendor != "postgresql":
            self.skipTest("Postgres only")
        with view.snapshot(), connection.cursor() as cur:
            cur.execute("SHOW transaction_isolation")
            self.assertEqual(cur.fetchone()[0], "repeatable read")


del timedelta
