"""M3 PR2: the consumer broker ops (plan §4–§9, §11): tickets at the command, the per-op authorization
matrix, the one accept transaction (replay, spend, recorded refusals), the final check of the principal,
guest tickets, the result push and the epoch bumps. Through the real broker RPC with a stub transport
(no device); the races are in ``test_consumer_races``."""
import io
import json
import uuid
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase
from django.utils import timezone

from appliances import bindings
from appliances.control import access, consumer, epoch, pipeline, push, results
from appliances.control.common import ACCEPTED, DISPATCHED, NOT_SENT, OBSERVED, REFUSED, SENT
from appliances.models import Appliance, AuthEpoch, Command, CommandRequest, CurrentValue
from broker import events_bridge, services, tickets, tokens
from broker.models import AppInstall, TicketUse
from broker.tests.base import auth, make_install, manifest, reset_broker
from hub import guest_access
from hub_settings.models import GuestShares

from .base import TYPE, appliance, limiter_on_clock, mint_page, with_vid
from .test_control import ControlBase, approve

CONTROL = "appliances.control:water_heater/1"
READ = "appliances.read:water_heater/1"
HISTORY = "appliances.history:water_heater/1"


def session_for(user=None):
    """A real session: signed in as ``user`` (through Django's login), or an anonymous guest's."""
    c = Client()
    if user is not None:
        c.force_login(user)
        return c.session.session_key
    from importlib import import_module

    s = import_module(settings.SESSION_ENGINE).SessionStore()
    s["bdh_guest"] = True
    s.create()
    return s.session_key


def consumer_install(app_id="dash", perms=(CONTROL,), granted=None, first_party=True, **kw):
    """A consumer app's install. ``first_party`` (the default): a container from a verified publisher on
    its admitted build, as the hub's own apps are (a third-party one commands too, and is marked)."""
    m = manifest(id=app_id, name="Dashboard", permissions=list(perms))
    if first_party:
        from .test_control import IMAGE

        kw.setdefault("runtime", AppInstall.CONTAINER)
        kw.setdefault("manifest_fetched_at", timezone.now())
        kw.setdefault("manifest_image", IMAGE)
        kw.setdefault("publisher", "blackdiamondhub")
        kw.setdefault("admitted_image", IMAGE)
    return make_install(app_id, manifest=m, requested=list(perms),
                        grants=list(perms) if granted is None else list(granted), **kw)


def data_shared(*installs, apps=()):
    """A guest list (``access.Shares``) with ``apps`` (their pages) and the appliance data of ``installs``
    (M8 plan §2.5: the install pk and the publisher the hub verified)."""
    from appliances.bindings import trusted_publisher

    rows = [AppInstall.objects.get(pk=getattr(i, "pk", i)) for i in installs]
    return access.Shares(apps, {(r.pk, trusted_publisher(r)) for r in rows if trusted_publisher(r)})


def set_shares(apps=(), connectors=()):
    """Save the guest list: ``apps`` (the apps guests can use) and ``connectors`` (installs whose appliance
    data guests may see), as two separate opt-ins."""
    entries = sorted([pk, pub] for pk, pub in data_shared(*connectors).connectors)
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(apps), "appliance_connectors": entries})


class ConsumerBase(ControlBase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        self.app = consumer_install()
        self.sk = session_for(self.admin)
        self.pushed = []
        patcher = mock.patch.object(events_bridge, "send_to_install",
                                    side_effect=lambda *a: self.pushed.append(a) or True)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- the broker ------------------------------------------------------------------------------------
    def call(self, op, payload, install=None):
        install = install or self.app
        install.refresh_from_db()
        payload = with_vid(payload) if op == "command" else payload
        return self.client.post(f"/_broker/rpc/appliances.{op}", json.dumps(payload),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(install))

    def ok(self, op, payload, install=None):
        resp = self.call(op, payload, install)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def error(self, op, payload, install=None):
        resp = self.call(op, payload, install)
        self.assertNotEqual(resp.status_code, 200, resp.content)
        return resp.status_code, resp.json()["error"]

    def mint(self, control="mode", value="eco", request_id="r1", key="heater", sk=None, user="admin",
             install=None, cls=None):
        install = install or self.app
        install.refresh_from_db()
        user = self.admin if user == "admin" else user
        cls = cls or ("admin" if user is not None else "guest")
        return mint_page(app_id=install.app_id, install_pk=install.pk, generation=install.generation,
                                 session_key=sk or self.sk, user_id=getattr(user, "pk", None), principal_class=cls,
                                 key=key, control=control, value=value, request_id=request_id)

    def command(self, control="mode", value="eco", request_id="r1", key="heater", ticket="mint", install=None,
                **extra):
        if ticket == "mint":
            ticket = self.mint(control, value, request_id, key, install=install)
        payload = {"key": key, "control": control, "value": value, "request_id": request_id, **extra}
        if ticket is not None:
            payload["ticket"] = ticket
        return self.ok("command", payload, install)

    def dispatch(self, result):
        return pipeline.dispatch(uuid.UUID(result["command_id"]), self.transport)

    def cmd(self, result):
        # r2 (b): a refusal that isn't recorded has no command id; say which, with the whole response,
        # instead of a bare DoesNotExist.
        self.assertTrue(result.get("command_id"), f"no command recorded; the full response: {result!r}")
        return Command.objects.get(pk=result["command_id"])


class CommandTests(ConsumerBase):
    def test_a_ticketed_command_is_accepted_sent_and_pushed_to_its_install(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.command()
        self.assertEqual((res["state"], res["request_id"], res["replayed"]), (ACCEPTED, "r1", False))
        cmd = self.cmd(res)
        from broker import names

        self.assertEqual((cmd.install_id, cmd.install_gen, cmd.app_name, cmd.via, cmd.principal_class),
                         (self.app.pk, self.app.generation, names.install_name(self.app), "page", "admin"))
        self.assertTrue(cmd.principal_ref)
        self.assertNotIn(self.sk, cmd.principal_ref)
        self.assertEqual(TicketUse.objects.count(), 1)
        with self.captureOnCommitCallbacks(execute=True):
            attempt = self.dispatch(res)
        self.assertEqual(attempt.outcome, SENT)
        self.assertEqual(len(self.transport.writes), 1)
        self.assertEqual([p[:3] for p in self.pushed],
                         [(self.app.pk, self.app.generation, f"_appliances/commands/{res['command_id']}")])
        self.assertEqual(self.pushed[0][3]["state"], DISPATCHED)
        self.assertEqual(set(self.pushed[0][3]), {"command_id", "state", "reason", "at", "value_observed"})

    def test_settling_clears_the_principal(self):
        res = self.command()
        self.dispatch(res)
        self.reading({"mode_setting": "eco"}, at=timezone.now().timestamp())
        cmd = self.cmd(res)
        self.assertEqual((cmd.state, cmd.principal_ref), (OBSERVED, ""))

    def test_no_ticket_is_needs_ticket_and_not_recorded(self):
        res = self.command(ticket=None)
        self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, "needs_ticket", None))
        self.assertFalse(Command.objects.exists())
        self.assertFalse(CommandRequest.objects.exists())

    def test_every_ticket_mismatch_is_the_same_bad_ticket(self):
        cases = {
            "tampered": self.mint()[:-4] + "AAAA",
            "another value": self.mint(value="electric"),
            "another control": self.mint(control="vacation", value=True),
            "another request id": self.mint(request_id="r2"),
            "another key": self.mint(key="other"),
            "another app": self.mint(install=consumer_install("other_app")),
            "not a ticket": "bdhpt1.nonsense",
        }
        for name, ticket in cases.items():
            with self.subTest(name):
                reset_broker()
                res = self.command(ticket=ticket)
                self.assertEqual((res["state"], res["reason"]), (REFUSED, "bad_ticket"))
        self.assertFalse(Command.objects.exists())
        self.assertFalse(TicketUse.objects.exists())

    def test_an_expired_ticket_is_bad(self):
        old = mint_page(app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                                session_key=self.sk, user_id=self.admin.pk, principal_class="admin", key="heater",
                                control="mode", value="eco", request_id="r1",
                                now=timezone.now().timestamp() - tickets.TTL - 2)
        self.assertEqual(self.command(ticket=old)["reason"], "bad_ticket")

    def test_the_vid_gate_a_missing_or_other_vid_is_bad_ticket(self):
        """M8 (plan §2.1 H1, m8-vid-gate): a page ticket stands only with the vid of the session it was minted
        for, as the app's signed identity carries it. Missing, another session's, a ticket minted without one,
        a non-string or an empty vid: all the same bad_ticket, nothing recorded, the ticket not spent."""
        from broker import visitor

        other = session_for(self.admin)
        mine = visitor.vid(self.sk)
        cases = {
            "no vid": (self.mint(), None),
            "another session's vid": (self.mint(), visitor.vid(other)),
            "an empty vid": (self.mint(), ""),
            "a vid that isn't a string": (self.mint(), 12345),
            "a vid one character longer": (self.mint(), mine + "x"),
            "a ticket minted without a vid": (tickets.mint_page(
                app_id="dash", install_pk=self.app.pk, generation=self.app.generation, session_key=self.sk,
                user_id=self.admin.pk, principal_class="admin", key="heater", control="mode", value="eco",
                request_id="r1"), mine),
        }
        for name, (ticket, vid) in cases.items():
            with self.subTest(name):
                reset_broker()
                extra = {} if vid is None else {"vid": vid}
                payload = {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                           "ticket": ticket, **extra}
                if vid is None:
                    resp = self.client.post("/_broker/rpc/appliances.command", json.dumps(payload),
                                            content_type="application/json", SERVER_PORT="8099",
                                            HTTP_AUTHORIZATION=auth(self.app))
                    self.assertEqual(resp.status_code, 200, resp.content)
                    res = resp.json()["result"]
                else:
                    res = self.ok("command", payload)
                self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, "bad_ticket", None))
        self.assertFalse(Command.objects.exists())
        self.assertFalse(TicketUse.objects.exists())
        self.assertEqual(self.transport.writes, [])
        # The negative control: the same ticket with its own session's vid is accepted.
        res = self.ok("command", {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                                  "ticket": self.mint(), "vid": mine})
        self.assertEqual(res["state"], ACCEPTED, res)


    def test_a_ticket_of_an_older_generation_is_bad(self):
        ticket = self.mint()
        rotate(self.app)
        self.assertEqual(self.command(ticket=ticket)["reason"], "bad_ticket")

    def test_a_ticket_is_spent_once(self):
        ticket = self.mint()
        self.assertEqual(self.command(ticket=ticket)["state"], ACCEPTED)
        Command.objects.all().delete()  # even with its request id forgotten, the ticket stays spent
        res = self.command(ticket=ticket)
        self.assertEqual(res["state"], REFUSED)
        self.assertEqual(TicketUse.objects.count(), 1)

    def test_a_signed_out_session_is_bad_ticket_and_spends_nothing(self):
        ticket = self.mint()
        from django.contrib.sessions.models import Session

        Session.objects.filter(session_key=self.sk).delete()
        self.assertEqual(self.command(ticket=ticket)["reason"], "bad_ticket")
        self.assertFalse(TicketUse.objects.exists())
        self.assertFalse(Command.objects.exists())

    def test_a_demoted_or_deactivated_admin_or_changed_password_is_bad_ticket(self):
        for change in ("is_staff", "is_active", "password"):
            with self.subTest(change):
                user = get_user_model().objects.create_user(f"u_{change}", is_staff=True, password="pw-1")
                self.sk = session_for(user)
                ticket = mint_page(app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                                           session_key=self.sk, user_id=user.pk, principal_class="admin",
                                           key="heater", control="mode", value="eco", request_id=f"r-{change}")
                if change == "password":
                    user.set_password("pw-2")
                else:
                    setattr(user, change, False)
                user.save()
                res = self.command(ticket=ticket, request_id=f"r-{change}")
                self.assertEqual(res["reason"], "bad_ticket")


class ReplayTests(ConsumerBase):
    """R4: one transaction for the replay lookup, the ticket, the spend and the result."""

    def test_a_lost_response_retried_with_the_same_ticket_returns_the_original(self):
        ticket = self.mint()
        first = self.command(ticket=ticket)
        again = self.command(ticket=ticket)
        self.assertEqual(again["command_id"], first["command_id"])
        self.assertEqual((again["replayed"], again["request_id"]), (True, "r1"))
        self.assertEqual(TicketUse.objects.count(), 1)
        self.assertEqual(Command.objects.count(), 1)

    def test_a_recorded_refusal_is_replayed_and_spends_one_ticket(self):
        self.approval.delete()  # control_not_approved: recorded
        ticket = self.mint()
        first = self.command(ticket=ticket)
        self.assertEqual((first["state"], first["reason"]), (REFUSED, "control_not_approved"))
        self.assertTrue(first["command_id"])
        approve(self.heater, self.admin)
        again = self.command(ticket=ticket)
        self.assertEqual((again["command_id"], again["reason"], again["replayed"]),
                         (first["command_id"], "control_not_approved", True))
        self.assertEqual(TicketUse.objects.count(), 1)

    def test_the_same_id_with_another_payload_is_request_id_reused_and_not_recorded(self):
        self.command()
        res = self.command(value="electric")
        self.assertEqual((res["state"], res["reason"], res["request_id"]), (REFUSED, "request_id_reused", "r1"))
        self.assertEqual(Command.objects.count(), 1)

    def test_a_bad_ticket_does_not_reserve_the_request_id(self):
        self.assertEqual(self.command(ticket="bdhpt1.x")["reason"], "bad_ticket")
        self.assertEqual(self.command()["state"], ACCEPTED)

    def test_a_rollback_after_the_spend_leaves_the_ticket_usable(self):
        ticket = self.mint()
        with mock.patch.object(CommandRequest.objects, "create", side_effect=RuntimeError("boom")):
            resp = self.call("command", {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                                         "ticket": ticket})
        self.assertEqual(resp.status_code, 500)
        self.assertFalse(Command.objects.exists())
        self.assertFalse(TicketUse.objects.exists())
        self.assertEqual(self.command(ticket=ticket)["state"], ACCEPTED)

    def test_every_result_but_a_refusal_carries_a_command_id(self):
        res = self.command()
        cmd = self.cmd(res)
        for state in ("accepted", "dispatched", "sent", "observed", "failed", "timed_out"):
            cmd.state = state
            out = results.wire(cmd)
            self.assertTrue(isinstance(out["command_id"], str) and uuid.UUID(out["command_id"]))
        stand_in = pipeline.unrecorded("bad_ticket")
        self.assertIsNone(results.wire(stand_in)["command_id"])
        stand_in.state = ACCEPTED
        with self.assertRaises(AssertionError):
            results.wire(stand_in)


class ReplayCallerTests(ConsumerBase):
    """Review r1 H (M8 §2.3.1): the credential and its session's vid are checked before the request id is
    looked up, and a receipt is replayed only to the caller (install, user, class and vid) that made it."""

    PAYLOAD = {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1"}

    def setUp(self):
        super().setUp()
        self.ticket = self.mint()
        self.first = self.command(ticket=self.ticket)
        self.assertEqual(self.first["state"], ACCEPTED)

    def raw(self, payload):
        """A command exactly as given: no vid added from the ticket."""
        reset_broker()  # the broker's per-install rate limit, not under test here
        resp = self.client.post("/_broker/rpc/appliances.command", json.dumps(payload),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(self.app))
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def assert_no_leak(self, res, reason):
        self.assertEqual((res["state"], res["reason"], res["command_id"], res.get("replayed")),
                         (REFUSED, reason, None, False), res)
        self.assertNotIn(self.first["command_id"], json.dumps(res))
        self.assertEqual(Command.objects.count(), 1)
        self.assertEqual(TicketUse.objects.count(), 1)

    def test_a_missing_malformed_or_foreign_vid_never_gets_the_receipt(self):
        from broker import visitor

        mine = visitor.vid(self.sk)
        cases = {
            "no vid": None,
            "an empty vid": "",
            "a vid that isn't a string": 12345,
            "a malformed vid": mine + "x",
            "another session's vid": visitor.vid(session_for(self.admin)),
        }
        for name, vid in cases.items():
            with self.subTest(name):
                payload = {**self.PAYLOAD, "ticket": self.ticket}
                if vid is not None:
                    payload["vid"] = vid
                self.assert_no_leak(self.raw(payload), "bad_ticket")

    def test_no_ticket_or_a_bad_one_never_gets_the_receipt(self):
        self.assert_no_leak(self.raw(dict(self.PAYLOAD)), "needs_ticket")
        self.assert_no_leak(self.command(ticket=self.ticket[:-4] + "AAAA"), "bad_ticket")

    def test_another_valid_caller_gets_request_id_reused_not_the_receipt(self):
        other_user = get_user_model().objects.create_user("other_admin", is_staff=True)
        callers = {
            "the same admin, another session": (session_for(self.admin), self.admin),
            "another admin": (session_for(other_user), other_user),
        }
        for name, (sk, user) in callers.items():
            with self.subTest(name):
                theirs = self.mint(sk=sk, user=user)
                self.assert_no_leak(self.command(ticket=theirs), "request_id_reused")

    def test_a_recorded_refusal_is_not_replayed_to_another_caller(self):
        self.approval.delete()  # control_not_approved: recorded
        first = self.command(request_id="r2", ticket=self.mint(request_id="r2"))
        self.assertEqual((first["reason"], bool(first["command_id"])), ("control_not_approved", True))
        res = self.command(request_id="r2", ticket=self.mint(request_id="r2", sk=session_for(self.admin)))
        self.assertEqual((res["reason"], res["command_id"], res["replayed"]), ("request_id_reused", None, False))

    def test_a_row_without_a_caller_is_never_replayed(self):
        """A receipt from before callers were stored can't be proven to be this caller's."""
        CommandRequest.objects.update(caller="")
        self.assert_no_leak(self.command(ticket=self.ticket), "request_id_reused")

    def test_the_caller_is_stored_with_the_receipt(self):
        from broker import visitor

        self.assertEqual(CommandRequest.objects.get().caller,
                         pipeline.caller_digest(self.admin.pk, "admin", visitor.vid(self.sk)))

    def test_the_same_session_retrying_gets_its_receipt(self):
        """The negative control: the same ticket, and a fresh ticket of the same session, are replayed."""
        for name, ticket in (("the same ticket", self.ticket), ("a fresh ticket", self.mint())):
            with self.subTest(name):
                again = self.command(ticket=ticket)
                self.assertEqual((again["command_id"], again["replayed"], again["state"]),
                                 (self.first["command_id"], True, ACCEPTED))
        self.assertEqual(Command.objects.count(), 1)
        self.assertEqual(TicketUse.objects.count(), 1)


class MatrixTests(ConsumerBase):
    """R3: every op, with and without a ticket, for visible, hidden and missing keys."""

    def setUp(self):
        super().setUp()
        self.other = consumer_install("other", perms=(READ,))
        for sensor, value in (("mode_setting", "eco"), ("setpoint", 50.0)):
            CurrentValue.objects.update_or_create(appliance=self.heater, sensor=sensor,
                                                  defaults={"value": value, "observed_at": timezone.now(),
                                                            "source": "esphome"})

    def payloads(self, key):
        now = timezone.now().timestamp()
        return {
            "state": {"key": key},
            "history": {"key": key, "sensor": "setpoint", "since": now - 3600, "until": now},
            "next_allowed": {"key": key, "control": "mode"},
            "open_commands": {"key": key},
        }

    def test_hidden_and_missing_keys_answer_identically(self):
        hidden = consumer_install("nosee", perms=("alerts",))
        for op, payload in self.payloads("heater").items():
            with self.subTest(op):
                missing = self.error(op, self.payloads("nope")[op], hidden)
                self.assertEqual(self.error(op, payload, hidden), missing)
                self.assertEqual(missing[1]["code"], "not_found")
        hidden_cmd = self.command(install=hidden, ticket=self.mint(install=hidden))
        missing_cmd = self.command(install=hidden, key="nope",
                                   ticket=self.mint(key="nope", install=hidden))
        self.assertEqual({k: v for k, v in hidden_cmd.items() if k != "at"},
                         {k: v for k, v in missing_cmd.items() if k != "at"})
        self.assertEqual(hidden_cmd["reason"], "not_granted")

    def test_a_page_ticket_on_a_read_op_is_refused_and_never_verified(self):
        """PR2's read ops take no ticket (``invalid``). M8's ``history`` takes a ``read`` ticket (plan §2.2), so
        a page ticket there is a ticket that doesn't stand (``bad_ticket``). Neither verifies it as a page's."""
        takes_read = {"history"}
        with mock.patch.object(tickets, "verify") as verify:
            for op, payload in self.payloads("heater").items():
                with self.subTest(op):
                    self.assertEqual(self.error(op, {**payload, "ticket": self.mint()})[1]["code"],
                                     "bad_ticket" if op in takes_read else "invalid")
            self.assertEqual(self.error("command_status", {"id": str(uuid.uuid4()), "ticket": "x"})[1]["code"],
                             "invalid")
        verify.assert_not_called()

    def test_shape_errors_come_first_for_hidden_and_missing_alike(self):
        hidden = consumer_install("nosee", perms=("alerts",))
        for key in ("heater", "nope"):
            self.assertEqual(self.error("history", {"key": key, "sensor": "Bad!", "since": 0, "until": 1}, hidden)
                             [1]["code"], "invalid")

    def test_reads_with_grants(self):
        state = self.ok("state", {"key": "heater"})["appliances"][0]
        self.assertEqual((state["key"], state["type"], state["values"]["mode_setting"]), ("heater", TYPE, "eco"))
        self.assertEqual(self.ok("state", {})["appliances"][0]["key"], "heater")
        self.assertEqual(self.ok("state", {}, self.other)["appliances"][0]["key"], "heater")
        self.assertEqual(self.error("history", self.payloads("heater")["history"], self.app)[1]["code"],
                         "not_found")  # control reads, but isn't history
        self.assertEqual(self.ok("next_allowed", {"key": "heater", "control": "mode"}), {"next_allowed_at": None})
        self.assertEqual(self.error("next_allowed", {"key": "heater", "control": "nope"})[1]["code"], "not_found")

    def test_history_limits(self):
        hist = consumer_install("hist", perms=(HISTORY,))
        now = timezone.now().timestamp()
        with mock.patch("appliance_history.store.iter_series", side_effect=lambda *a, **k: iter(())):
            self.assertEqual(self.ok("history", self.payloads("heater")["history"], hist)["points"], [])
            for bad in ({"since": now, "until": now - 1}, {"since": now - 32 * 86400, "until": now},
                        {"since": now - 60, "until": now, "step": 10}):
                with self.subTest(bad):
                    self.assertEqual(self.error("history", {"key": "heater", "sensor": "setpoint", **bad}, hist)
                                     [1]["code"], "invalid")
            self.assertEqual(self.error("history", {"key": "heater", "sensor": "nope", "since": now - 60,
                                                    "until": now}, hist)[1]["code"], "not_found")

    def test_open_commands_and_status_are_the_submitting_installs_only(self):
        res = self.command()
        mine = self.ok("open_commands", {"key": "heater"})["commands"]
        self.assertEqual([c["command_id"] for c in mine], [res["command_id"]])
        self.assertEqual(self.ok("open_commands", {"key": "heater"}, self.other)["commands"], [])
        self.assertEqual(self.ok("command_status", {"id": res["command_id"]})["state"], ACCEPTED)
        self.assertEqual(self.error("command_status", {"id": res["command_id"]}, self.other),
                         self.error("command_status", {"id": str(uuid.uuid4())}, self.other))

    def test_status_after_a_reinstall_of_the_same_app_is_not_found(self):
        res = self.command()
        rotate(self.app, pending=False)  # another generation: the old one's commands aren't this one's
        self.assertEqual(self.error("command_status", {"id": res["command_id"]})[1]["code"], "not_found")


class OwnBindingTests(ConsumerBase):
    """S13: a connector reads and commands its own appliances (not history), with no grant."""

    def test_own_binding_reads_and_commands_but_has_no_history(self):
        conn = self.install
        self.assertEqual(self.ok("state", {"key": "heater"}, conn)["appliances"][0]["key"], "heater")
        self.assertEqual(self.ok("next_allowed", {"key": "heater", "control": "mode"}, conn),
                         {"next_allowed_at": None})
        now = timezone.now().timestamp()
        self.assertEqual(self.error("history", {"key": "heater", "sensor": "setpoint", "since": now - 60,
                                                "until": now}, conn)[1]["code"], "not_found")
        sk = session_for(self.admin)
        ticket = mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                   session_key=sk, user_id=self.admin.pk, principal_class="admin", key="heater",
                                   control="mode", value="eco", request_id="own")
        res = self.command(install=conn, ticket=ticket, request_id="own")
        self.assertEqual(res["state"], ACCEPTED)

    def test_own_binding_commands_still_need_allow_control(self):
        self.approval.delete()
        conn = self.install
        ticket = mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                   session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                   key="heater", control="mode", value="eco", request_id="own")
        self.assertEqual(self.command(install=conn, ticket=ticket, request_id="own")["reason"],
                         "control_not_approved")


def rotate(install, pending=True):
    """A token rotation through the one writer (``tokens.switch_generation``) under the identity locks."""
    from django.db import transaction

    with transaction.atomic():
        row = bindings.lock_identity(install.pk)
        new = tokens.next_generation(row.app_id, row.generation, image=tokens.build_of(row))
        tokens.switch_generation(row, new, pending=pending)
    install.refresh_from_db()
    return install


class FinalCheckTests(ConsumerBase):
    """H2/H3: the final check re-validates the principal and the install; zero writes when it fails."""

    def accepted(self):
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED)
        return res

    def assertRefusedUnsent(self, res, reason="authority_changed"):
        attempt = self.dispatch(res)
        cmd = self.cmd(res)
        self.assertEqual((cmd.state, cmd.reason), (REFUSED, reason))
        if attempt is not None:
            self.assertEqual(attempt.outcome, NOT_SENT)
        self.assertEqual(self.transport.writes, [])

    def test_sign_out_after_accept(self):
        res = self.accepted()
        from django.contrib.sessions.models import Session

        Session.objects.filter(session_key=self.sk).delete()
        self.assertRefusedUnsent(res)

    def test_password_change_demotion_and_deactivation_after_accept_change_no_epoch(self):
        for change in ("password", "is_staff", "is_active"):
            with self.subTest(change):
                self.transport.writes.clear()
                self.admin.refresh_from_db()
                self.admin.is_staff = self.admin.is_active = True
                self.admin.save()
                self.sk = session_for(self.admin)
                res = self.command(request_id=f"r-{change}", value="eco" if change != "is_staff" else "electric")
                self.assertEqual(res["state"], ACCEPTED, res)
                before = epoch.current(self.heater.pk)
                if change == "password":
                    self.admin.set_password("new-pw")
                else:
                    setattr(self.admin, change, False)
                self.admin.save()
                self.assertEqual(epoch.current(self.heater.pk), before)
                self.assertRefusedUnsent(res)

    def test_a_bad_hash_session_is_left_as_it_was(self):
        from django.contrib.sessions.models import Session

        res = self.accepted()
        self.admin.set_password("new-pw")
        self.admin.save()
        data = Session.objects.get(session_key=self.sk).session_data
        self.assertRefusedUnsent(res)
        self.assertEqual(Session.objects.get(session_key=self.sk).session_data, data)

    def test_a_token_rotation_before_the_final_check_refuses(self):
        res = self.accepted()
        rotate(self.app)
        self.assertRefusedUnsent(res)

    def test_a_rotation_of_the_connector_refuses_its_own_command(self):
        conn = self.install
        ticket = mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                   session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                   key="heater", control="mode", value="eco", request_id="own")
        res = self.command(install=conn, ticket=ticket, request_id="own")
        before = epoch.current(self.heater.pk)
        rotate(conn)
        self.assertNotEqual(epoch.current(self.heater.pk), before)
        self.assertRefusedUnsent(res)

    def test_a_grant_revoked_after_accept_refuses(self):
        res = self.accepted()
        services.set_permissions("dash", [])
        self.assertRefusedUnsent(res)

    def test_the_principal_bounds_the_send_deadline(self):
        res = self.accepted()
        from django.contrib.sessions.models import Session

        from appliances.control.transport import NotSent

        Session.objects.filter(session_key=self.sk).update(expire_date=timezone.now() + timedelta(seconds=1))
        seen = []

        def late(appliance_pk, ticket, translated, send_by_ts, wait=1.0):
            seen.append(send_by_ts)
            raise NotSent("deadline")

        with mock.patch.object(self.transport, "send", side_effect=late):
            attempt = self.dispatch(res)
        self.assertLessEqual(seen[0], (timezone.now() + timedelta(seconds=2)).timestamp())
        self.assertEqual((attempt.outcome, attempt.reason), (NOT_SENT, "authority_changed"))
        self.assertEqual(self.cmd(res).reason, "authority_changed")


class BumpTests(ConsumerBase):
    """Epoch bumps per trigger: A1 (covered by X's grant) and A2 (not), both on connector A; B1 on B."""

    def setUp(self):
        super().setUp()
        self.a1 = self.heater
        self.b_conn = make_install("conn_b", manifest=manifest(id="conn_b", kind="connector",
                                                                 appliance_types=[TYPE], permissions=["appliances.report"]),
                                   requested=["appliances.report"])
        self.b1 = appliance(self.b_conn, key="b1", name="B heater")
        AuthEpoch.objects.get_or_create(appliance=self.b1)

    def epochs(self):
        return {a.key: epoch.current(a.pk)[1] for a in Appliance.objects.all()}

    def test_a_control_grant_change_bumps_what_either_set_covers(self):
        before = self.epochs()
        services.set_permissions("dash", [])
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"heater", "b1"})  # both water heaters

    def test_a_change_that_does_not_touch_control_bumps_nothing(self):
        app = consumer_install("reader", perms=(READ, "alerts"))
        before = self.epochs()
        services.set_permissions("reader", [READ])
        self.assertEqual(self.epochs(), before)
        self.assertTrue(app)

    def test_a_rotation_bumps_the_commandable_set_only(self):
        before = self.epochs()
        rotate(self.b_conn)
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"b1"})

    def test_a_queued_command_on_a_bumped_appliance_is_refused_and_one_elsewhere_dispatches(self):
        res = self.command()
        rotate(self.b_conn)
        self.assertEqual(self.dispatch(res).outcome, SENT)  # heater untouched
        res2 = self.command(request_id="r2", value="electric")
        rotate(self.install)
        self.dispatch(res2)
        self.assertEqual((self.cmd(res2).state, self.cmd(res2).reason), (REFUSED, "authority_changed"))
        self.assertEqual(len(self.transport.writes), 1)

    def test_a_sharing_change_bumps_the_target_side_and_the_callers_open_guest_targets(self):
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["conn_b"]})
        before = self.epochs()
        guest_access.save_all([], expected_revision=GuestShares.objects.get(pk=1).revision, by="test")
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"b1"})

    def test_unsharing_a_caller_bumps_its_open_guest_targets(self):
        # The caller side alone: "dash" is no connector, so the only bump is its open guest command's target.
        res = self.command()
        Command.objects.filter(pk=self.cmd(res).pk).update(principal_class="guest")
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["dash"]})
        before = self.epochs()
        guest_access.save_all([], expected_revision=GuestShares.objects.get(pk=1).revision, by="test")
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"heater"})

    def test_sharing_a_caller_bumps_its_open_admin_targets_too(self):
        # Its open admin commands' targets are bumped on either change of its entry too: conservative since
        # an admin's command lifts the app-level cap (an in-flight one is refused and resent, never judged
        # against a guest list that changed under it).
        self.command()
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": []})
        for apps in (["dash"], []):
            with self.subTest(apps), mock.patch.object(guest_access, "can_share", return_value=True):
                before = self.epochs()
                guest_access.save_all(apps, expected_revision=GuestShares.objects.get(pk=1).revision, by="test")
                after = self.epochs()
                self.assertEqual({k for k in after if after[k] != before[k]}, {"heater"})

    def test_session_and_user_changes_bump_nothing(self):
        before = self.epochs()
        self.admin.set_password("x")
        self.admin.is_staff = False
        self.admin.save()
        from django.contrib.sessions.models import Session

        Session.objects.all().delete()
        self.assertEqual(self.epochs(), before)


def guest_mode(test):
    """For the rest of ``test``: ``water_heater/1``'s mode control is guest-allowed (no base control is
    today; M5's "Guests can feed" is the first), so the guest path is reached past ``guest_not_allowed``."""
    import dataclasses

    from appliances.control import common

    real = common.contract_of

    def contract_of(appliance):
        c = real(appliance)
        if c is None or c.id != TYPE:
            return c
        mode = dataclasses.replace(c.controls["mode"], guest=True, rate={"guest": "30/h", "admin": "6/h"})
        return dataclasses.replace(c, controls={**c.controls, "mode": mode})

    from appliances.control import view

    for module in (pipeline, consumer, access, view):
        patcher = mock.patch.object(module, "contract_of", contract_of)
        patcher.start()
        test.addCleanup(patcher.stop)
    if not getattr(test, "heater_rule", False):
        # The water heater stands in for a guest-commandable type here; M8's hard rule that a guest never
        # commands one (access.GUEST_CONTROL_FORBIDDEN) is tested on its own, unpatched (HeaterRuleTests).
        patcher = mock.patch.object(access, "GUEST_CONTROL_FORBIDDEN", frozenset())
        patcher.start()
        test.addCleanup(patcher.stop)


class GuestTests(ConsumerBase):
    """H4: a guest ticket is always narrowed to guest-shared connectors and normal targets, decided from
    locked rows; the caller's own eligibility is checked too."""

    def setUp(self):
        super().setUp()
        guest_mode(self)
        AppInstall.objects.filter(pk=self.app.pk).update(
            runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
            version="1.2.0")
        AppInstall.objects.filter(pk=self.install.pk).update(version="1.2.0")
        self.app.refresh_from_db()
        views = {a.app_id: {"app_id": a.app_id, "status": "installed", "installed_version": a.version,
                            "image": a.manifest_image, "upgrade_stage": None}
                 for a in AppInstall.objects.all()}
        patcher = mock.patch.object(guest_access, "views_uncached", return_value=views)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gsk = session_for(None)

    def share(self, *apps):
        """``apps`` on the guest list. Naming the connector (``rheem_hpwh``) is an admin giving both opt-ins:
        its pages and its appliance data (each one alone is tested in ``test_app_view.GuestOptInTests``)."""
        set_shares(apps, [self.install] if "rheem_hpwh" in apps else ())

    def guest_command(self, request_id="g1", value="eco", **kw):
        ticket = self.mint(value=value, request_id=request_id, sk=self.gsk, user=None)
        return self.command(ticket=ticket, value=value, request_id=request_id, **kw)

    def test_a_guest_ticket_needs_the_target_connector_shared(self):
        self.share("dash")  # the caller is capped: the target isn't a guest target
        res = self.guest_command()
        self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, "not_granted", None))
        self.assertFalse(TicketUse.objects.exists())

    def test_the_vid_gate_holds_for_a_guest_ticket(self):
        """Shared both sides, a guest ticket with no vid or an admin session's vid is bad_ticket; its own is in."""
        from broker import visitor

        self.share("dash", "rheem_hpwh")
        for vid in (None, visitor.vid(self.sk)):
            with self.subTest(vid=vid):
                reset_broker()
                payload = {"key": "heater", "control": "mode", "value": "eco", "request_id": "g1",
                           "ticket": self.mint(request_id="g1", sk=self.gsk, user=None)}
                if vid is not None:
                    payload["vid"] = vid
                    res = self.ok("command", payload)
                else:
                    resp = self.client.post("/_broker/rpc/appliances.command", json.dumps(payload),
                                            content_type="application/json", SERVER_PORT="8099",
                                            HTTP_AUTHORIZATION=auth(self.app))
                    res = resp.json()["result"]
                self.assertEqual((res["state"], res["reason"]), (REFUSED, "bad_ticket"))
        self.assertFalse(Command.objects.exists())
        self.assertFalse(TicketUse.objects.exists())
        self.assertEqual(self.guest_command()["state"], ACCEPTED)

    def test_a_guest_ticket_needs_the_caller_eligible(self):
        self.share("rheem_hpwh")
        res = self.guest_command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_shared"))
        self.assertTrue(res["command_id"])  # recorded under its request id
        self.assertEqual(TicketUse.objects.count(), 1)

    def test_shared_both_sides_is_accepted_then_an_unshare_refuses_with_zero_writes(self):
        self.share("dash", "rheem_hpwh")
        res = self.guest_command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.share("dash")  # the target's connector unshared (a direct row write: no bump)
        attempt = self.dispatch(res)
        self.assertEqual(attempt.outcome, NOT_SENT)
        self.assertEqual(self.cmd(res).reason, "not_shared")
        self.assertEqual(self.transport.writes, [])

    def test_the_callers_unshare_after_accept_refuses_at_the_final_check(self):
        self.share("dash", "rheem_hpwh")
        res = self.guest_command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.share("rheem_hpwh")
        self.dispatch(res)
        self.assertEqual(self.cmd(res).reason, "not_shared")
        self.assertEqual(self.transport.writes, [])

    def test_a_cached_yes_does_not_count(self):
        self.share()
        with mock.patch.object(guest_access, "guest_can_use", return_value=True), \
                mock.patch.object(guest_access, "catalog_guest_can_use", return_value=True):
            res = self.guest_command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_shared"))

    def test_an_admin_command_from_a_caller_that_becomes_guest_usable_is_capped_at_the_final_check(self):
        # r1 H4, the cross-connector transition: an admin ticket's command from "dash" is accepted while dash
        # isn't on the guest list; sharing dash (its target's connector rheem_hpwh stays unshared) caps it
        # to guest targets, so the final check refuses with zero writes, through the real sharing writer.
        self.share()
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        before = epoch.current(self.heater.pk)
        with mock.patch.object(guest_access, "can_share", return_value=True):
            guest_access.save_all(["dash"], expected_revision=GuestShares.objects.get(pk=1).revision, by="test")
        self.assertNotEqual(epoch.current(self.heater.pk), before)
        self.dispatch(res)
        self.assertEqual((self.cmd(res).state, self.cmd(res).reason), (REFUSED, "authority_changed"))
        self.assertEqual(self.transport.writes, [])

    def test_an_admin_command_from_a_guest_usable_caller_is_not_capped_at_the_final_check(self):
        # Reversed from r1 H4 (Stefan): an admin's command lifts the app-level cap, at accept and at the final
        # check alike, so the caller becoming guest-usable (a direct row write: no bump) doesn't stop it.
        self.share()
        res = self.command()
        self.share("dash")
        with self.captureOnCommitCallbacks(execute=True):
            self.dispatch(res)
        self.assertNotEqual(self.cmd(res).state, REFUSED)
        self.assertEqual(len(self.transport.writes), 1)

    def test_a_guest_command_from_a_caller_that_becomes_capped_is_still_rechecked_without_a_bump(self):
        self.share("dash", "rheem_hpwh")
        res = self.guest_command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.share("dash")
        self.dispatch(res)
        self.assertEqual((self.cmd(res).state, self.cmd(res).reason), (REFUSED, "not_shared"))
        self.assertEqual(self.transport.writes, [])

    def test_a_guest_ticket_for_a_non_guest_control_is_refused(self):
        self.share("dash", "rheem_hpwh")
        ticket = self.mint(control="setpoint", value=50, request_id="g2", sk=self.gsk, user=None)
        res = self.command(control="setpoint", value=50, request_id="g2", ticket=ticket)
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "guest_not_allowed"))

    def test_a_sensitive_target_is_not_granted_for_a_guest_ticket(self):
        self.share("dash", "rheem_hpwh")
        with mock.patch.object(access, "normal", return_value=False):
            res = self.guest_command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_granted"))

    def test_a_guest_usable_connector_does_not_see_its_own_sensitive_appliance_but_its_admin_commands_it(self):
        # Its own view (no ticket) is capped; an admin's ticket lifts the app-level cap (reversed from r1 H4).
        conn = self.install
        self.share("rheem_hpwh")
        with mock.patch.object(access, "guest_target", return_value=False):
            self.assertEqual(self.error("state", {"key": "heater"}, conn)[1]["code"], "not_found")
            ticket = mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                       session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                       key="heater", control="mode", value="eco", request_id="own")
            self.assertEqual(self.command(install=conn, ticket=ticket, request_id="own")["state"], ACCEPTED)
            gticket = tickets.mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                        session_key=self.gsk, user_id=None, principal_class="guest",
                                        key="heater", control="mode", value="eco", request_id="own-g")
            self.assertEqual(self.command(install=conn, ticket=gticket, request_id="own-g")["reason"], "not_granted")
        self.assertEqual(self.ok("state", {"key": "heater"}, conn)["appliances"][0]["key"], "heater")


class PushTests(ConsumerBase):
    """R5/H5: a result goes to the submitting install, signed with its generation's token only."""

    def setUp(self):
        super().setUp()
        self.sent = []

        class Resp:
            status_code = 200

            def close(self):
                pass

        def send(install, token, method, path, payload, timeout=None):
            self.sent.append((install.app_id, token, path, payload))
            return Resp()

        patcher = mock.patch("broker.remote.send_pinned_token", side_effect=send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def push(self, res):
        cmd = self.cmd(res)
        return events_bridge.push_pinned(cmd.install_id, cmd.install_gen,
                                         {"topic": f"{push.TOPIC}{cmd.pk}", "data": results.wire(cmd), "time": 0})

    def test_pinned_to_the_generation_it_was_submitted_with(self):
        from bdh_sdk.identity import app_token

        res = self.command()
        self.assertEqual(res.get("state"), ACCEPTED, f"not accepted; the full response: {res!r}")
        self.assertTrue(self.push(res))
        self.assertEqual(self.sent[0][1], app_token(settings.SECRET_KEY, "dash", self.app.generation))
        self.assertEqual(self.sent[0][2], "/_bdh/events")
        self.assertEqual(set(self.sent[0][3]["data"]), {"command_id", "state", "reason", "at", "value_observed"})

    def test_nothing_is_sent_while_a_rotation_is_pending_or_after_it(self):
        res = self.command()
        rotate(self.app, pending=True)
        self.assertFalse(self.push(res))
        tokens.confirm_token(self.app, self.app.generation)
        self.assertFalse(self.push(res))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ok("open_commands", {"key": "heater"})["commands"], [])  # another generation's

    def test_a_pending_token_change_alone_stops_the_push(self):
        res = self.command()
        AppInstall.objects.filter(pk=self.app.pk).update(settings_pending=True)  # same generation, pending
        self.assertFalse(self.push(res))
        self.assertEqual(self.sent, [])

    def test_the_push_is_addressed_by_install_and_generation_never_by_app_id(self):
        res = self.command()
        cmd = self.cmd(res)
        AppInstall.objects.filter(pk=self.app.pk).delete()
        again = consumer_install()  # the same app id again: a new install
        with mock.patch.object(events_bridge, "send_to_install") as queued:
            push._queue(cmd.pk)
        queued.assert_called_once()
        self.assertEqual(queued.call_args.args[:2], (cmd.install_id, cmd.install_gen))
        self.assertNotEqual(queued.call_args.args[0], again.pk)
        self.assertFalse(events_bridge.push_pinned(*queued.call_args.args[:2], {"topic": "t", "data": {}, "time": 0}))
        self.assertEqual(self.sent, [])

    def test_an_uninstalled_or_reinstalled_install_gets_nothing(self):
        res = self.command()
        AppInstall.objects.filter(pk=self.app.pk).delete()
        consumer_install()  # the same app id again: a new install
        self.assertFalse(self.push(res))
        self.assertEqual(self.sent, [])

    def test_hub_ui_commands_are_not_pushed(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.submit(value="eco")
        self.assertEqual(self.pushed, [])

    def test_the_push_never_confirms_a_token(self):
        res = self.command()
        with mock.patch.object(tokens, "confirm_token") as confirm:
            self.push(res)
        confirm.assert_not_called()

    def test_every_state_writer_pushes(self):
        import inspect

        src = inspect.getsource(pipeline.settle) + inspect.getsource(pipeline.final_check)
        self.assertEqual(src.count("push.changed("), 2)
        for fn in (pipeline._refuse, pipeline.supersede):
            self.assertIn("settle(", inspect.getsource(fn))


class CallerTests(ConsumerBase):
    """r1 H3: the CALLER signs with its current generation, minted for the build admitted for it now, at
    accept and again in the final check; every CLI writer goes through the authority fence. Zero writes
    whenever it no longer holds. Its publisher is not checked (Stefan's ruling replacing r1 H2)."""

    def assertRefusedUnsent(self, res, reason="authority_changed"):
        self.dispatch(res)
        cmd = self.cmd(res)
        self.assertEqual((cmd.state, cmd.reason), (REFUSED, reason))
        self.assertEqual(self.transport.writes, [])

    def assertNothingTaken(self, res, reason="not_granted"):
        self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, reason, None))
        self.assertFalse(Command.objects.exists())
        self.assertFalse(TicketUse.objects.exists())

    def assertCommands(self, **change):
        """Stefan's ruling: the admin's Control appliances grant is the only gate; a caller from another
        publisher, with no verified publisher or outside a container commands like a first-party one."""
        AppInstall.objects.filter(pk=self.app.pk).update(**change)
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.dispatch(res)
        self.assertEqual(self.cmd(res).state, DISPATCHED)
        self.assertEqual(len(self.transport.writes), 1)

    def test_a_caller_from_another_publisher_with_a_grant_and_a_ticket_can_command(self):
        self.assertCommands(publisher="acme")

    def test_a_caller_with_no_verified_publisher_can_command(self):
        self.assertCommands(publisher="")

    def test_a_caller_outside_a_container_can_command(self):
        self.assertCommands(runtime=AppInstall.EXTERNAL)

    def test_a_publisher_change_after_accept_still_sends(self):
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        AppInstall.objects.filter(pk=self.app.pk).update(publisher="acme")
        self.dispatch(res)
        self.assertEqual(self.cmd(res).state, DISPATCHED)
        self.assertEqual(len(self.transport.writes), 1)

    def test_admission_lost_before_the_handoff_refuses_with_zero_writes(self):
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        AppInstall.objects.filter(pk=self.app.pk).update(admitted_image="ghcr.io/x/y@sha256:" + "e" * 64)
        self.assertRefusedUnsent(res)

    def test_the_previous_generation_of_a_pending_rotation_cannot_command(self):
        from bdh_sdk.identity import app_token

        old = self.app.generation
        ticket = self.mint()  # minted for the generation it signs with, before the rotation
        rotate(self.app, pending=True)
        self.assertEqual(self.app.previous_generation, old)
        resp = self.client.post("/_broker/rpc/appliances.command",
                                json.dumps(with_vid({"key": "heater", "control": "mode", "value": "eco",
                                                     "request_id": "r1", "ticket": ticket})),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=f"Bearer {app_token(settings.SECRET_KEY, 'dash', old)}")
        self.assertEqual(resp.status_code, 200, resp.content)  # the old token still reads during the rotation
        self.assertNothingTaken(resp.json()["result"])

    def test_an_admitted_third_party_target_with_approval_and_a_granted_caller_can_be_commanded(self):
        """r2: the target connector's publisher isn't a gate either (its admitted build and approval are)."""
        AppInstall.objects.filter(pk=self.install.pk).update(publisher="acme")
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.dispatch(res)
        self.assertEqual(self.cmd(res).state, DISPATCHED)
        self.assertEqual(len(self.transport.writes), 1)

    def test_the_current_token_cannot_command_while_its_rotation_is_pending(self):
        """r2: a same-build update minted a new generation and the app hasn't confirmed it: even a ticket
        and token of that CURRENT generation are refused at accept, nothing taken, nothing written."""
        before = self.app.generation
        rotate(self.app, pending=True)  # same build (tokens.build_of), rotation pending
        # A same-build update that also swaps Home Assistant access: presenting the new token only marks
        # it seen (tokens.confirm_token), the rotation stays pending until the swap settles.
        AppInstall.objects.filter(pk=self.app.pk).update(pending_access={"generation": self.app.generation})
        self.assertNotEqual(self.app.generation, before)
        res = self.command()
        row = AppInstall.objects.get(pk=self.app.pk)
        self.assertTrue(row.settings_pending)  # still pending after the request signed with the new token
        self.assertTrue(row.pending_access.get("seen"))
        self.assertNothingTaken(res)
        self.assertEqual(self.transport.writes, [])

    def test_a_rotation_pending_before_the_final_check_refuses_with_zero_writes(self):
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        # A same-build update that kept the generation (nothing minted) but waits on the app through
        # settings_pending: the generation the command captured is still current, only the pending
        # rotation stands between it and the send.
        AppInstall.objects.filter(pk=self.app.pk).update(settings_pending=True,
                                                         previous_generation=self.app.generation)
        self.assertEqual(self.cmd(res).install_gen, AppInstall.objects.get(pk=self.app.pk).generation)
        self.assertRefusedUnsent(res)

    def test_every_cli_change_after_accept_refuses_with_zero_writes(self):
        from django.core.management import call_command

        for name, args in (("disable", ["--disable"]), ("request", ["--request", READ]),
                           ("grant", ["--grant", READ]), ("remove", ["--remove"])):
            with self.subTest(name):
                self.transport.writes.clear()
                res = self.command(request_id=f"r-{name}")
                self.assertEqual(res["state"], ACCEPTED, res)
                before = AuthEpoch.objects.get(appliance=self.heater).auth_epoch
                with mock.patch("broker.remote.fetch_manifest"):
                    call_command("broker_app", "dash", *args, stdout=io.StringIO())
                # The fence: the CLI bumped the app's commandable set in its own transaction, so the claim
                # refuses it (not only txn B's re-check).
                self.assertGreater(AuthEpoch.objects.get(appliance=self.heater).auth_epoch, before, name)
                self.assertRefusedUnsent(res)
                consumer_install_reset(self)

    def test_a_replay_from_another_generation_is_deduped_but_not_shown_the_earlier_result(self):
        first = self.command()
        rotate(self.app, pending=False)
        again = self.command()  # the same request id and payload, a ticket of the new generation
        self.assertEqual((again["state"], again["reason"], again["command_id"]), (REFUSED, "request_id_reused", None))
        self.assertNotIn(first["command_id"], json.dumps(again))
        self.assertEqual(Command.objects.count(), 1)


def consumer_install_reset(test):
    """Back to a fresh first-party "dash" (and its admin session) between subtests."""
    Command.objects.all().delete()
    CommandRequest.objects.all().delete()
    TicketUse.objects.all().delete()
    AppInstall.objects.filter(app_id="dash").delete()
    test.app = consumer_install()
    test.sk = session_for(test.admin)
    reset_broker()


class TicketTimeTests(ConsumerBase):
    """r1 M6: the ticket's TTL at the spend, the captured principal end in txn B, and the clean-ups."""

    def test_a_ticket_that_runs_out_while_waiting_for_the_locks_is_bad_and_unspent(self):
        import dataclasses

        real = tickets.verify

        def verified_then_waited(*a, **kw):
            claim = real(*a, **kw)
            return dataclasses.replace(claim, iat=claim.iat - tickets.TTL - 1)  # it ran out meanwhile

        with mock.patch.object(tickets, "verify", side_effect=verified_then_waited):
            res = self.command()
        self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, "bad_ticket", None))
        self.assertFalse(TicketUse.objects.exists())
        self.assertFalse(Command.objects.exists())

    def test_the_spend_is_kept_until_the_ticket_could_no_longer_verify(self):
        self.command()
        use = TicketUse.objects.get()
        claim_end = timezone.now() + timedelta(seconds=tickets.TTL)
        self.assertLessEqual(use.expires, claim_end + timedelta(seconds=6))
        self.assertGreater(use.expires, claim_end - timedelta(seconds=5))

    def test_a_captured_principal_end_that_passed_refuses_in_txn_b(self):
        res = self.command()
        Command.objects.filter(pk=res["command_id"]).update(principal_until=timezone.now() - timedelta(seconds=1))
        self.dispatch(res)
        self.assertEqual((self.cmd(res).state, self.cmd(res).reason), (REFUSED, "authority_changed"))
        self.assertEqual(self.transport.writes, [])

    def test_a_renewed_session_does_not_extend_the_captured_end(self):
        from django.contrib.sessions.models import Session

        from appliances.control.transport import NotSent

        res = self.command()
        end = timezone.now() + timedelta(seconds=1)
        Command.objects.filter(pk=res["command_id"]).update(principal_until=end)
        Session.objects.filter(session_key=self.sk).update(expire_date=timezone.now() + timedelta(days=30))
        seen = []

        def late(appliance_pk, ticket, translated, send_by_ts, wait=1.0):
            seen.append(send_by_ts)
            raise NotSent("deadline")

        with mock.patch.object(self.transport, "send", side_effect=late):
            self.dispatch(res)
        self.assertTrue(seen)
        self.assertLessEqual(seen[0], end.timestamp())

    def test_an_immediate_refusal_keeps_no_principal(self):
        self.approval.delete()
        res = self.command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "control_not_approved"))
        cmd = self.cmd(res)
        self.assertEqual((cmd.principal_ref, cmd.settled_at is not None), ("", True))

    def test_the_sweep_drops_expired_ticket_uses_only(self):
        now = timezone.now()
        TicketUse.objects.create(tid_hash="a" * 64, app_id="dash", expires=now - timedelta(seconds=1))
        TicketUse.objects.create(tid_hash="b" * 64, app_id="dash", expires=now + timedelta(seconds=60))
        pipeline.sweep(now)
        self.assertEqual(list(TicketUse.objects.values_list("tid_hash", flat=True)), ["b" * 64])


class HistoryRangeTests(ConsumerBase):
    """r1 M9: the longest range (exactly 31 days, ``until`` inclusive) is answered against the real store."""

    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        from appliance_history import store

        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.store = store

    def test_exactly_31_days_returns_every_point_including_the_last_instant(self):
        hist = consumer_install("hist", perms=(HISTORY,))
        until = float(int(timezone.now().timestamp()) - 60)
        since = until - self.store.MAX_OBS_RANGE.total_seconds()
        for at, v in ((since, 40.0), (since + 86400, 45.0), (until, 50.0)):
            self.store.ingest("heater", {"setpoint": v}, at, "esphome")
            self.store._state.last.clear()
        self.store.flush(force=True)
        out = self.ok("history", {"key": "heater", "sensor": "setpoint", "since": since, "until": until}, hist)
        self.assertEqual([p[1] for p in out["points"]], [40.0, 45.0, 50.0])
        self.assertEqual(out["points"][-1][0], until)
        over = self.error("history", {"key": "heater", "sensor": "setpoint", "since": since - 1, "until": until},
                          hist)
        self.assertEqual(over[1]["code"], "invalid")


class PinnedSendTests(SimpleTestCase):
    """r1 M7: the push's send follows no redirect and ends by its total deadline, whatever the app does."""

    def serve(self, handler):
        import http.server

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        srv.daemon_threads = True
        import threading

        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def install(self, srv):
        import types

        return types.SimpleNamespace(app_id="dash", upstream=f"http://127.0.0.1:{srv.server_address[1]}")

    def test_a_redirect_is_an_answer_and_never_followed(self):
        import http.server

        from broker import remote

        hits = []

        class Other(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        other = self.serve(Other)

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{other.server_address[1]}/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        resp = remote.send_pinned_token(self.install(self.serve(Redirect)), "tok", "POST", "/_bdh/events",
                                        {"topic": "t"})
        self.assertEqual(resp.status_code, 307)
        self.assertEqual(hits, [])

    def test_an_app_that_drips_its_answer_is_cut_at_the_deadline(self):
        import http.server
        import time as _time

        import requests

        from broker import remote

        class Drip(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Length", "100000")
                self.end_headers()
                try:
                    for _ in range(200):
                        self.wfile.write(b"x")  # one byte every 0.1 s: never idle long enough to time out
                        self.wfile.flush()
                        _time.sleep(0.1)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        started = _time.monotonic()
        with self.assertRaises(requests.Timeout):
            remote.send_pinned_token(self.install(self.serve(Drip)), "tok", "POST", "/_bdh/events", {"t": 1},
                                     deadline=1.0)
        self.assertLess(_time.monotonic() - started, 2.0)

    def test_the_default_deadline_is_a_few_seconds(self):
        from broker import remote

        self.assertLessEqual(remote.PUSH_DEADLINE, 5.0)


class RpcTests(ConsumerBase):
    def test_the_six_ops_are_registered_and_rate_limited(self):
        from broker import ratelimit, rpc

        for op in ("state", "history", "command", "next_allowed", "open_commands", "command_status"):
            self.assertIn(f"appliances.{op}", rpc.OPS)
            self.assertIn(f"appliances.{op}", ratelimit.SLOW)
        self.assertIn("appliances.command", rpc.AUDITED)

    def test_over_the_limit_is_rate_limited_with_retry_after(self):
        limiter_on_clock(self, lambda: 1000.0)  # frozen: a slow runner must not refill the burst mid-loop
        for _ in range(10):
            self.call("state", {"key": "heater"})
        status, err = self.error("state", {"key": "heater"})
        self.assertEqual((status, err["code"]), (429, "rate_limited"))
        self.assertGreater(err["retry_after"], 0)
