"""M8a-1 (e): ``appliances.authorize`` (plan §2.2, H1) and ``appliances.own_open_commands`` (plan §3.2, M10).

- ``authorize`` answers exactly as the op it names: a parity table over principals, grants, the guest cap
  and appliance states compares it with the real ``view`` and ``history`` answers;
- each op's own grant (a history-only revocation fails ``history``, never ``view``); a read ticket is
  required and must stand (``vid`` included); ``rev`` comes from the same snapshot; nothing is memoised;
- ``own_open_commands``: this install's own open commands of its current generation, whatever the cap,
  with nothing but the id and ``observe_by``.
"""
from django.utils import timezone

from appliances.control.common import FINAL
from appliances.models import Appliance, Command, ViewRev
from broker import visitor
from broker.tests.base import reset_broker

from .test_app_history import HistoryOpBase
from .test_app_view import ViewBase
from .test_consumer import CONTROL, HISTORY, READ, consumer_install, rotate, session_for, set_shares

class AuthorizeBase(HistoryOpBase):
    def setUp(self):
        super().setUp()
        self.gsk = session_for(None)

    def guest(self, **payload):
        return {"ticket": self.read_ticket(sk=self.gsk, user=None), "vid": visitor.vid(self.gsk), **payload}

    def call(self, op, payload, install=None):
        reset_broker()  # these tests ask far more often than the rate limits allow
        return super().call(op, payload, install)

    def auth(self, who, op, install=None, **extra):
        payload = {**who(), "op": op, **extra}
        return self.call("authorize", payload, install)

    def outcome(self, resp):
        return "ok" if resp.status_code == 200 else resp.json()["error"]["code"]


class AuthorizeShapeTests(AuthorizeBase):
    def test_registered_rate_limited_and_not_audited(self):
        from broker import ratelimit, rpc

        for op in ("appliances.authorize", "appliances.own_open_commands"):
            with self.subTest(op):
                self.assertIn(op, rpc.OPS)
                self.assertIn(op, ratelimit.SLOW)
                self.assertNotIn(op, rpc.AUDITED)
        self.assertEqual(ratelimit.SLOW["appliances.authorize"], (5.0, 20.0))
        self.assertEqual(ratelimit.SLOW["appliances.own_open_commands"], (1.0, 5.0))

    def test_bad_shapes_are_invalid(self):
        admin = self.as_admin()
        for payload in ({**admin}, {**admin, "op": "command"}, {**admin, "op": "history"},
                        {**admin, "op": "history", "key": "heater"}, {**admin, "op": "changes"},
                        {**admin, "op": "view", "sensor": "setpoint"}, {"op": "view"},
                        {**admin, "op": "view", "key": "Not A Key!"}):
            with self.subTest(payload={k: v for k, v in payload.items() if k != "ticket"}):
                self.assertEqual(self.error("authorize", payload)[1]["code"], "invalid")

    def test_answers_the_principal_and_the_rev(self):
        ViewRev.objects.update_or_create(pk=1, defaults={"rev": 17})
        self.assertEqual(self.ok("authorize", self.as_admin(op="view")), {"ok": True, "cls": "admin", "rev": 17})
        set_shares(["home_appliances", "rheem_hpwh"], [self.install])
        self.assertEqual(self.ok("authorize", self.guest(op="view", key="heater")),
                         {"ok": True, "cls": "guest", "rev": 17})

    def test_only_a_standing_read_ticket(self):
        other = session_for(self.admin)
        cases = {
            "a status ticket": {"ticket": self.status_ticket("admin")},
            "a page ticket": {"ticket": self.mint(install=self.app), "vid": visitor.vid(self.sk)},
            "another session's vid": {"ticket": self.read_ticket(), "vid": visitor.vid(other)},
            "no vid": {"ticket": self.read_ticket(), "vid": None},
            "garbage": {"ticket": "x"},
        }
        for name, extra in cases.items():
            for op in ("view", "history"):
                with self.subTest(name, op=op):
                    payload = {**extra, "op": op, "key": "heater"}
                    if op == "history":
                        payload["sensor"] = "setpoint"
                    status, err = self.error("authorize", payload)
                    self.assertEqual((status, err["code"]), (403, "bad_ticket"))

    def test_admin_only_ops_need_an_admin_read_ticket(self):
        set_shares(["home_appliances", "rheem_hpwh"], [self.install])
        for op in ("view_detail", "changes"):
            with self.subTest(op):
                self.assertEqual(self.ok("authorize", self.as_admin(op=op, key="heater"))["cls"], "admin")
                status, err = self.error("authorize", self.guest(op=op, key="heater"))
                self.assertEqual((status, err["code"]), (403, "not_admitted"))


class AuthorizeGrantTests(AuthorizeBase):
    def test_each_op_needs_its_own_grant(self):
        """A history-only revocation fails ``history`` but not ``view``; a read revocation fails the rest."""
        def drop(perm):
            self.app.refresh_from_db()
            perms = [p for p in self.app.granted_permissions if p != perm]
            type(self.app).objects.filter(pk=self.app.pk).update(granted_permissions=perms)

        hist = {"op": "history", "key": "heater", "sensor": "setpoint"}
        self.ok("authorize", self.as_admin(**hist))
        drop(HISTORY)
        self.assertEqual(self.error("authorize", self.as_admin(**hist))[1]["code"], "not_found")
        for op in ("view", "view_detail", "changes"):
            self.ok("authorize", self.as_admin(op=op, key="heater"))
        drop(READ)
        drop(CONTROL)  # a control grant reads too
        for op in ("view", "view_detail", "changes"):
            with self.subTest(op):
                self.assertEqual(self.error("authorize", self.as_admin(op=op, key="heater"))[1]["code"],
                                 "not_found")

    def test_never_memoised(self):
        """Two calls around a revocation answer differently; so do two around a guest unshare."""
        hist = {"op": "history", "key": "heater", "sensor": "setpoint"}
        self.ok("authorize", self.as_admin(**hist))
        perms = [p for p in self.app.granted_permissions if p != HISTORY]
        type(self.app).objects.filter(pk=self.app.pk).update(granted_permissions=perms)
        self.assertEqual(self.error("authorize", self.as_admin(**hist))[1]["code"], "not_found")
        set_shares(["home_appliances", "rheem_hpwh"], [self.install])
        self.ok("authorize", self.guest(op="view", key="heater"))
        set_shares(["home_appliances"], [])
        self.assertEqual(self.error("authorize", self.guest(op="view", key="heater"))[1]["code"], "not_found")

    def test_a_disabled_install_is_refused_as_the_op_is(self):
        payload = self.as_admin(op="view")
        type(self.app).objects.filter(pk=self.app.pk).update(enabled=False)
        self.assertEqual(self.error("authorize", payload), self.error("view", self.as_admin()))

    def test_a_retired_generation_is_refused(self):
        payload = self.as_admin(op="view")
        rotate(self.app, pending=False)
        self.assertEqual(self.error("authorize", payload)[1]["code"], "bad_ticket")

    def test_unknown_key_and_unknown_sensor(self):
        self.assertEqual(self.error("authorize", self.as_admin(op="view", key="nope"))[1]["code"], "not_found")
        self.assertEqual(self.error("authorize", self.as_admin(op="history", key="heater", sensor="nope")),
                         self.error("history", {**self.ask("nope"), **self.as_admin()}))


class AuthorizeParityTests(AuthorizeBase):
    """The class test: for every principal, grant set, share state and appliance state, ``authorize`` says
    ok exactly when the op it names answers, and refuses with the op's own error code otherwise."""

    def ask_view(self, who, detail):
        payload = {**who(), "key": "heater"}
        if detail:
            payload["detail"] = True
        return self.call("view", payload)

    def ask_history(self, who):
        return self.call("history", {**self.ask("setpoint"), **who()})

    def check_all(self, label):
        whos = {"admin": self.as_admin, "guest": self.guest}
        for wname, who in whos.items():
            for op in ("view", "view_detail", "history"):
                with self.subTest(label, who=wname, op=op):
                    if op == "history":
                        real = self.ask_history(who)
                        got = self.auth(who, op, key="heater", sensor="setpoint")
                    else:
                        real = self.ask_view(who, op == "view_detail")
                        got = self.auth(who, op, key="heater")
                    self.assertEqual(self.outcome(got), self.outcome(real))

    def test_parity_across_states(self):
        heater = Appliance.objects.get(pk=self.heater.pk)
        variants = [
            ("nothing shared", lambda: set_shares([], [])),
            ("only the app shared", lambda: set_shares(["home_appliances"], [])),
            ("app and connector data shared", lambda: set_shares(["home_appliances", "rheem_hpwh"], [self.install])),
            ("connector data shared, app not", lambda: set_shares(["rheem_hpwh"], [self.install])),
        ]
        for label, apply in variants:
            apply()
            self.check_all(label)
            Appliance.objects.filter(pk=heater.pk).update(remove_requested_at=timezone.now())
            self.check_all(label + ", being removed")
            Appliance.objects.filter(pk=heater.pk).update(remove_requested_at=None)
            type(self.install).objects.filter(pk=self.install.pk).update(enabled=False)
            self.check_all(label + ", connector stopped")
            type(self.install).objects.filter(pk=self.install.pk).update(enabled=True)

    def test_parity_across_grants(self):
        set_shares(["home_appliances", "rheem_hpwh"], [self.install])
        for perms in ((READ,), (HISTORY,), (READ, HISTORY), (CONTROL,), ()):
            type(self.app).objects.filter(pk=self.app.pk).update(granted_permissions=list(perms),
                                                                  requested_permissions=list(perms))
            self.check_all(f"grants {perms}")


class OwnOpenCommandsTests(ViewBase):
    def call(self, op, payload, install=None):
        reset_broker()
        return super().call(op, payload, install)

    def test_only_this_installs_open_commands_with_only_id_and_deadline(self):
        mine = self.command(request_id="a")
        other = consumer_install("other_app", perms=(CONTROL,))
        self.command(request_id="b", install=other)
        out = self.ok("own_open_commands", {})
        self.assertEqual([c["command_id"] for c in out["commands"]], [mine["command_id"]])
        row = out["commands"][0]
        self.assertEqual(set(row), {"command_id", "observe_by"})
        self.assertEqual(row["observe_by"], Command.objects.get(pk=mine["command_id"]).observe_by.timestamp())
        self.assertNotIn("heater", str(out))
        self.assertNotIn("eco", str(out))

    def test_final_commands_are_left_out(self):
        res = self.command(request_id="a")
        for state in FINAL:
            with self.subTest(state):
                Command.objects.filter(pk=res["command_id"]).update(state=state, settled_at=timezone.now())
                self.assertEqual(self.ok("own_open_commands", {})["commands"], [])

    def test_whatever_the_guest_cap(self):
        """M10: the app guest-usable, an admin's heater command pending: the app still learns it (to hold)."""
        res = self.command(request_id="a")
        set_shares(["home_appliances"], [])
        self.assertEqual(self.ok("view", {})["appliances"], [])
        self.assertEqual([c["command_id"] for c in self.ok("own_open_commands", {})["commands"]],
                         [res["command_id"]])

    def test_a_new_generation_doesnt_see_the_old_ones(self):
        self.command(request_id="a")
        rotate(self.app, pending=False)
        self.assertEqual(self.ok("own_open_commands", {})["commands"], [])

    def test_takes_no_parameters(self):
        for payload in ({"key": "heater"}, {"ticket": "x"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.error("own_open_commands", payload)[1]["code"], "invalid")
