"""M3 PR2 parity with the SDK (plan §11 R7, r1 M10): the shared seam vectors run against the hub's real ops
and against ``bdh_sdk.testing.appliances.FakeAppliances``; one scripted scenario runs against both; the
known differences between the two are asserted here, so they stay visible until the fake follows.

Deferred to the e2e execute half (M5's register, describe, preflight and execute): the ``descriptor``,
``preflight`` and ``reconcile`` sections, and the ``check_command`` vectors that narrow by a descriptor."""
import json
from importlib import resources

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap
from bdh_sdk.testing.appliances import FakeAppliances, run_seam_vector

from appliances.control.common import ACCEPTED, REFUSED
from appliances.models import Command, CommandRequest
from broker.models import TicketUse
from broker.tests.base import reset_broker

from .test_consumer import CONTROL, HISTORY, READ, ConsumerBase, consumer_install

VECTORS = json.loads(resources.files("bdh_sdk.testing").joinpath("seam_vectors.json").read_text())
DEFERRED = ("descriptor", "preflight", "reconcile")
#: water_heater/1 stands in for lights/1 in the accept vectors: the hub rig binds a heater.
AS_HEATER = {True: "eco", False: "electric"}


def fake_op(fake):
    """The fake's consumer as an SDK 0.67 app calls it: a command carries its ticket's session vid (M8 H1),
    as the hub side's ``with_vid`` does, so the parity is of the same request."""
    def op(name, payload):
        if name == "command" and isinstance(payload.get("ticket"), str) and "vid" not in payload:
            payload = {**payload, "vid": fake.ticket_vid(payload["ticket"])}
        return fake.consumer(name, payload)
    return op


def fresh(test):
    Command.objects.all().delete()
    CommandRequest.objects.all().delete()
    TicketUse.objects.all().delete()
    reset_broker()


class VectorTests(ConsumerBase):
    def test_the_vector_file_is_the_seam_this_hub_speaks(self):
        self.assertEqual(VECTORS["seam"], 1)
        self.assertEqual(set(VECTORS) - {"seam", "about"},
                         {"check_command", "accept", *DEFERRED})

    def test_check_command_vectors(self):
        """Every vector against the fake; every one without a descriptor against the hub's check (the very
        function its accept runs, ``pipeline.accept``), and the water heater's through the real broker op."""
        ran = 0
        for case in VECTORS["check_command"]:
            with self.subTest(case["name"]):
                self.assertEqual(run_seam_vector("check_command", case), case["expect"])
                if case.get("descriptor"):
                    continue  # descriptors arrive with M5's describe
                try:
                    hub = {"ok": contracts.check_command(ap.contract(case["contract"]), case["control"],
                                                         case["value"])}
                except contracts.CommandError as exc:
                    hub = {"reason": exc.reason}
                self.assertEqual(hub, case["expect"])
                if case["contract"] == "water_heater/1":
                    fresh(self)
                    rid = f"v{ran}"
                    ticket = self.mint(case["control"], case["value"], rid)
                    res = self.command(case["control"], case["value"], rid, ticket=ticket)
                    if "ok" in case["expect"]:
                        self.assertEqual(res["state"], ACCEPTED, res)
                    else:
                        self.assertEqual((res["state"], res["reason"]), (REFUSED, case["expect"]["reason"]))
                    ran += 1
        self.assertEqual(ran, 5)

    def test_accept_vectors_through_the_real_op_and_the_fake(self):
        for case in VECTORS["accept"]:
            with self.subTest(case["name"]):
                self.assertEqual(run_seam_vector("accept", case), case["expect"])
                fresh(self)
                out = []
                for step in case["steps"]:
                    value = AS_HEATER[step["command"]]
                    out.append(self.command("mode", value, step["request_id"],
                                            ticket=self.mint("mode", value, step["request_id"])))
                got = {}
                if "same_command" in case["expect"]:
                    got["same_command"] = len({r["command_id"] for r in out}) == 1 and out[0]["command_id"] is not None
                if "tickets_used" in case["expect"]:
                    got["tickets_used"] = TicketUse.objects.count()
                if "last" in case["expect"]:
                    got["last"] = {"state": out[-1]["state"], "reason": out[-1]["reason"]}
                self.assertEqual(got, case["expect"])


class ScenarioTests(ConsumerBase):
    """One script, both backends: grant, ticket, command, replay, a reused id, status, next_allowed and
    open_commands. Compared by state, reason and shape (ids and times differ)."""

    def fake(self):
        fake = FakeAppliances("dash", grants=[CONTROL, READ], auto_dispatch=False)
        fake.add("heater", "water_heater/1", values={"mode_setting": "eco"}, connector="rheem_hpwh")
        return fake

    def script(self, op, ticket):
        steps = []
        steps.append(op("command", {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                                    "ticket": ticket("eco", "r1")}))
        steps.append(op("command", {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                                    "ticket": ticket("eco", "r1")}))
        steps.append(op("command", {"key": "heater", "control": "mode", "value": "electric", "request_id": "r1",
                                    "ticket": ticket("electric", "r1")}))
        steps.append(op("command", {"key": "heater", "control": "mode", "value": "eco", "request_id": "r2"}))
        steps.append(op("command_status", {"id": steps[0]["command_id"]}))
        steps.append(op("next_allowed", {"key": "heater", "control": "mode"}))
        steps.append(op("open_commands", {"key": "heater"}))
        return steps

    @staticmethod
    def shape(steps):
        out = []
        for s in steps:
            if "commands" in s:
                out.append(("open", [c["state"] for c in s["commands"]]))
            elif "next_allowed_at" in s:
                out.append(("next", sorted(s)))
            else:
                out.append((s["state"], s.get("reason"), s.get("replayed", False), bool(s.get("command_id"))))
        return out

    def test_the_same_script_gives_the_same_answers(self):
        fake = self.fake()
        theirs = self.script(fake_op(fake), lambda v, r: fake.ticket("heater", "mode", v, request_id=r))
        ours = self.script(lambda op, p: self.ok(op, p),
                           lambda v, r: self.mint("mode", v, r))
        self.assertEqual(self.shape(ours), self.shape(theirs))
        self.assertEqual(self.shape(ours)[:4], [(ACCEPTED, None, False, True), (ACCEPTED, None, True, True),
                                                (REFUSED, "request_id_reused", False, False),
                                                (REFUSED, "needs_ticket", False, False)])
        self.assertEqual(ours[1]["command_id"], ours[0]["command_id"])


class KnownDifferenceTests(ConsumerBase):
    """Where the 0.66 fake and the hub differ today (plan §11 R7); each goes to M5 as a fake follow-up.
    When the fake changes, its half of the test fails, and the difference is dropped from this list."""

    def test_1_the_hub_records_a_refusal_after_the_ticket_the_fake_does_not(self):
        self.approval.delete()  # control_not_approved: a §5 step 7 refusal
        res = self.command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "control_not_approved"))
        self.assertTrue(res["command_id"])
        fake = FakeAppliances("dash", grants=[READ], auto_dispatch=False)
        fake.add("heater", "water_heater/1")
        theirs = fake_op(fake)("command", {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                                           "ticket": fake.ticket("heater", "mode", "eco", request_id="r1")})
        self.assertEqual((theirs["state"], theirs["reason"], theirs["command_id"]), (REFUSED, "not_granted", None))

    def test_2_the_hub_scopes_request_ids_by_install_the_fake_by_app(self):
        first = self.command()
        self.assertEqual(CommandRequest.objects.get().scope, f"inst:{self.app.pk}")
        Command.objects.filter(pk=first["command_id"]).update(install_id=None)
        from broker.models import AppInstall

        AppInstall.objects.filter(pk=self.app.pk).delete()
        self.app = consumer_install()  # a reinstall: another install, so the id is fresh
        again = self.command()
        self.assertEqual(again["state"], ACCEPTED)
        self.assertNotEqual(again["command_id"], first["command_id"])

    def test_3_a_ticket_on_a_read_is_invalid_at_the_hub_the_fake_reads_by_it(self):
        self.assertEqual(self.error("state", {"key": "heater", "ticket": self.mint()})[1]["code"], "invalid")
        fake = FakeAppliances("dash", grants=[READ])
        fake.add("heater", "water_heater/1")
        self.assertEqual(fake.consumer("state", {"key": "heater", "ticket": fake.ticket("heater")})
                         ["appliances"][0]["key"], "heater")

    def test_4_own_binding_has_no_history_at_the_hub_the_fake_gives_it(self):
        import time

        now = time.time()
        payload = {"key": "heater", "sensor": "setpoint", "since": now - 60, "until": now}
        self.assertEqual(self.error("history", payload, self.install)[1]["code"], "not_found")
        fake = FakeAppliances("rheem_hpwh")  # no grants: its own binding
        fake.add("heater", "water_heater/1")
        self.assertEqual(fake.consumer("history", payload)["points"], [])

    def test_5_needs_screen_ordering_is_unreachable_in_pr2(self):
        # The fake checks the value digest after needs_screen; no contract the hub commands in PR2 has a
        # screen-confirmed control, so the difference can't show yet (it lands with M5's screen path).
        # Where both are reachable they agree: no control grant is not_granted before the value is looked at.
        self.assertFalse([n for n, c in ap.contract("water_heater/1").controls.items() if c.confirm == "screen"])
        reader = consumer_install("reader", perms=(READ, HISTORY))
        res = self.command("mode", "turbo", "rv", install=reader, ticket=self.mint("mode", "turbo", "rv",
                                                                                   install=reader))
        fake = FakeAppliances("reader", grants=[READ], auto_dispatch=False)
        fake.add("heater", "water_heater/1")
        theirs = fake_op(fake)("command", {"key": "heater", "control": "mode", "value": "turbo", "request_id": "rv",
                                           "ticket": fake.ticket("heater", "mode", "turbo", request_id="rv")})
        self.assertEqual((res["state"], res["reason"]), (theirs["state"], theirs["reason"]))
        self.assertEqual(theirs["reason"], "not_granted")


class VidOrderTests(ConsumerBase):
    """M8 ruling: the vid is checked before any grant, at the hub and in the fake alike. A ticket without its
    session's vid is bad_ticket on an install with no control grant, and for an appliance that isn't there,
    so an unbound ticket never shows whether a grant (or the appliance) exists."""

    def test_no_vid_is_bad_ticket_before_the_grant_in_both(self):
        from broker import visitor

        reader = consumer_install("reader", perms=(READ, HISTORY))
        fake = FakeAppliances("reader", grants=[READ], auto_dispatch=False)
        fake.add("heater", "water_heater/1")
        sends = {"no vid": (None, None), "another session's vid": (visitor.vid("someone-else"), fake.vid("s2"))}
        for key in ("heater", "ghost"):
            for name, (hub_vid, fake_vid) in sends.items():
                with self.subTest(key=key, vid=name):
                    fresh(self)
                    rid = f"o-{key}"
                    res = self.command("mode", "eco", rid, key=key, install=reader, vid=hub_vid,
                                       ticket=self.mint("mode", "eco", rid, key=key, install=reader))
                    base = {"key": key, "control": "mode", "value": "eco"}
                    payload = {**base, "request_id": rid,
                               "ticket": str(fake.ticket(key, "mode", "eco", request_id=rid))}
                    if fake_vid is not None:
                        payload["vid"] = fake_vid
                    theirs = fake.consumer("command", payload)
                    self.assertEqual((res["state"], res["reason"]), (REFUSED, "bad_ticket"))
                    self.assertEqual((theirs["state"], theirs["reason"]), (REFUSED, "bad_ticket"))
                    self.assertFalse(TicketUse.objects.exists())
                    # Positive control: with its vid the same request reaches the grant, in both.
                    res = self.command("mode", "eco", rid + "v", key=key, install=reader,
                                       ticket=self.mint("mode", "eco", rid + "v", key=key, install=reader))
                    theirs = fake_op(fake)("command", {**base, "request_id": rid + "v", "ticket": str(
                        fake.ticket(key, "mode", "eco", request_id=rid + "v"))})
                    self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_granted"))
                    self.assertEqual((theirs["state"], theirs["reason"]), (REFUSED, "not_granted"))


class ReplayCallerParityTests(ConsumerBase):
    """Review r1 H (M8 §2.3.1), in both: with a receipt for r1, the first session's ticket sent with no vid
    or another session's is bad_ticket, another session's own valid ticket is request_id_reused, and only
    the first session's retry is replayed. Never another session's command id."""

    @staticmethod
    def script(op, ticket, vid_of, mine, theirs):
        base = {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1"}
        first = ticket(mine)
        out = [op("command", {**base, "ticket": first, "vid": vid_of(mine)}),
               op("command", {**base, "ticket": first}),
               op("command", {**base, "ticket": first, "vid": vid_of(theirs)}),
               op("command", {**base, "ticket": ticket(theirs), "vid": vid_of(theirs)}),
               op("command", {**base, "ticket": first, "vid": vid_of(mine)})]
        return out

    @staticmethod
    def shape(steps):
        return [(s["state"], s.get("reason"), s.get("replayed", False), bool(s.get("command_id"))) for s in steps]

    def test_only_the_same_session_gets_the_replay_in_both(self):
        from broker import visitor

        from .test_consumer import session_for

        fake = FakeAppliances("dash", grants=[CONTROL, READ], auto_dispatch=False)
        fake.add("heater", "water_heater/1", values={"mode_setting": "eco"}, connector="rheem_hpwh")
        theirs = self.script(fake.consumer, lambda s: str(fake.ticket("heater", "mode", "eco", request_id="r1",
                                                                       session=s)),
                             fake.vid, "s1", "s2")
        other = session_for(self.admin)
        ours = self.script(lambda op, p: self.raw(p), lambda sk: self.mint("mode", "eco", "r1", sk=sk),
                           visitor.vid, self.sk, other)
        expect = [(ACCEPTED, None, False, True), (REFUSED, "bad_ticket", False, False),
                  (REFUSED, "bad_ticket", False, False), (REFUSED, "request_id_reused", False, False),
                  (ACCEPTED, None, True, True)]
        self.assertEqual(self.shape(ours), expect)
        self.assertEqual(self.shape(theirs), expect)
        for steps in (ours, theirs):
            self.assertEqual(steps[4]["command_id"], steps[0]["command_id"])
            for s in steps[1:4]:
                self.assertNotIn(steps[0]["command_id"], json.dumps(s))

    def raw(self, payload):
        import json as _json

        from broker.tests.base import auth

        reset_broker()  # the broker's per-install rate limit, not under test here
        resp = self.client.post("/_broker/rpc/appliances.command", _json.dumps(payload),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(self.app))
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]
