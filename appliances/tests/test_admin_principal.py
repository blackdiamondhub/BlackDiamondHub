"""The control path is principal-aware: an admin at the screen gets the admin view, never the app's capped one.

M8's ``access.visible(..., principal=)`` lifts the app-level guest cap for ``"admin"`` and narrows it for
``"guest"``; ``view`` and ``history`` already pass the verified principal. The H2 control path didn't, so an
app on the guest list whose own appliances aren't shared with guests (PetKit at Mercer Island, Dec 10)
refused its admin's every feed: prepare ``not_granted``, and ``next_allowed`` ``not_found`` on page load.

The rule under test (plan-admin-principal.md):

- every seam that knows a verified principal passes it to ``visible``: confirm prepare and redeem (the
  session's), the page-ticket mint (the session's), the broker command's gate (the ticket's claim), the
  final check before send (the command's), and the keyed reads ``state``, ``next_allowed`` and
  ``open_commands`` when they carry a read ticket (``vid`` included), as ``view`` and ``history`` do;
- an admin lifts the app-level cap only: grants, approval, the binding and the live row still decide;
- a guest's answers are exactly today's (the app's capped view plus the guest checks each seam has);
- a call with no verified viewer (no ticket) keeps the app's own, capped view.
"""
import ast
import uuid
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from appliances.models import Appliance, Command, Confirmation
from broker import tickets, visitor
from hub import guest_access

from .test_consumer import ConsumerBase, session_for, set_shares
from .test_h2_s14 import S14Base, page_client, post


def capped(apps, connectors=()):
    """Save the guest list (``apps``, and the installs in ``connectors`` shared) and drop any cached copy."""
    set_shares(apps=apps, connectors=connectors)
    guest_access.invalidate()


def strip_at(res):
    return {k: v for k, v in res.items() if k != "at"}


# -- the broker ops, for the water heater's own connector on the guest list -------------------------------

class _CappedOwn(ConsumerBase):
    """The water heater's own connector (``self.conn``, rheem_hpwh) on the guest list, its data not shared:
    its own view hides its heater."""

    def setUp(self):
        super().setUp()
        self.conn = self.install
        self.guest_sk = session_for(None)
        capped([self.conn.app_id])

    def read_ticket(self, admin=True, key_sk=None):
        self.conn.refresh_from_db()
        sk = key_sk or (self.sk if admin else self.guest_sk)
        return {"ticket": tickets.mint_read(app_id=self.conn.app_id, install_pk=self.conn.pk,
                                            generation=self.conn.generation, session_key=sk,
                                            user_id=self.admin.pk if admin else None,
                                            principal_class="admin" if admin else "guest", vid=visitor.vid(sk)),
                "vid": visitor.vid(sk)}

    @staticmethod
    def keyed_reads(key="heater"):
        """The keyed reads a page makes for its viewer, as SDK 0.67 sends them."""
        return [("state", {"key": key}),
                ("next_allowed", {"key": key, "control": "mode"}),
                ("open_commands", {"key": key, "reasons": 2})]

    def page_ticket(self, admin=True, request_id="own", key="heater"):
        self.conn.refresh_from_db()
        sk = self.sk if admin else self.guest_sk
        return tickets.mint_page(app_id=self.conn.app_id, install_pk=self.conn.pk, generation=self.conn.generation,
                                 session_key=sk, user_id=self.admin.pk if admin else None,
                                 principal_class="admin" if admin else "guest", key=key, control="mode",
                                 value="eco", request_id=request_id, vid=visitor.vid(sk))

    def own_command(self, admin=True, request_id="own", key="heater"):
        ticket = self.page_ticket(admin, request_id, key)
        return self.command(install=self.conn, key=key, ticket=ticket, request_id=request_id, reasons=2,
                            vid=visitor.vid(self.sk if admin else self.guest_sk))


class AdminReadsTests(_CappedOwn):
    def test_negative_control_view_already_lifts_the_cap_for_an_admin(self):
        """``view`` passes the principal today: what the other reads must match."""
        res = self.ok("view", {"key": "heater", **self.read_ticket()}, self.conn)
        self.assertEqual([a["key"] for a in res["appliances"]], ["heater"])

    def test_an_admin_read_ticket_reads_its_own_capped_heater(self):
        for op, payload in self.keyed_reads():
            with self.subTest(op):
                self.ok(op, {**payload, **self.read_ticket()}, self.conn)

    def test_next_allowed_gives_a_real_answer_to_an_admin(self):
        res = self.ok("next_allowed", {"key": "heater", "control": "mode", **self.read_ticket()}, self.conn)
        self.assertEqual(res, {"next_allowed_at": None})

    def test_a_state_list_with_an_admin_read_ticket_names_it(self):
        res = self.ok("state", self.read_ticket(), self.conn)
        self.assertEqual([a["key"] for a in res["appliances"]], ["heater"])

    def test_a_guest_read_ticket_is_capped_as_an_unknown_key(self):
        for (op, payload), (_op, missing) in zip(self.keyed_reads(), self.keyed_reads("nope")):
            with self.subTest(op):
                got = self.error(op, {**payload, **self.read_ticket(admin=False)}, self.conn)
                self.assertEqual(got, self.error(op, {**missing, **self.read_ticket(admin=False)}, self.conn))
                self.assertEqual(got[1]["code"], "not_found")
        self.assertEqual(self.ok("state", self.read_ticket(admin=False), self.conn)["appliances"], [])

    def test_no_ticket_keeps_the_apps_capped_view(self):
        """SDK 0.66 / PetKit 0.3.0b2 send no ticket: exactly today's answers."""
        for (op, payload), (_op, missing) in zip(self.keyed_reads(), self.keyed_reads("nope")):
            with self.subTest(op):
                got = self.error(op, payload, self.conn)
                self.assertEqual(got, self.error(op, missing, self.conn))
                self.assertEqual(got[1]["code"], "not_found")
        self.assertEqual(self.ok("state", {}, self.conn)["appliances"], [])

    def test_a_ticket_that_doesnt_stand_is_bad_ticket(self):
        for op, payload in self.keyed_reads():
            with self.subTest(op):
                bad = {**payload, **self.read_ticket(), "vid": "someone_else"}
                self.assertEqual(self.error(op, bad, self.conn)[1]["code"], "bad_ticket")

    def test_a_page_ticket_on_a_read_is_bad_ticket_and_never_verified_as_a_page_ticket(self):
        with mock.patch.object(tickets, "verify") as verify:
            for op, payload in self.keyed_reads():
                with self.subTest(op):
                    got = self.error(op, {**payload, "ticket": self.page_ticket()}, self.conn)
                    self.assertEqual(got[1]["code"], "bad_ticket")
        verify.assert_not_called()

    def test_an_admin_never_gains_a_grant(self):
        """The admin lifts the app-level cap only: an app with no grant still can't see it."""
        other = self.app  # "dash": control only, no read grant
        other.refresh_from_db()
        sk = self.sk
        ticket = tickets.mint_read(app_id=other.app_id, install_pk=other.pk, generation=other.generation,
                                   session_key=sk, user_id=self.admin.pk, principal_class="admin",
                                   vid=visitor.vid(sk))
        capped([other.app_id])
        for op, payload in self.keyed_reads():
            with self.subTest(op):
                self.assertEqual(self.error(op, {**payload, "ticket": ticket, "vid": visitor.vid(sk)}, other)[1]
                                 ["code"], "not_found")

    def test_an_unapproved_own_appliance_stays_hidden_from_an_admin(self):
        Appliance.objects.filter(pk=self.heater.pk).update(approved_at=None)
        for op, payload in self.keyed_reads():
            with self.subTest(op):
                self.assertEqual(self.error(op, {**payload, **self.read_ticket()}, self.conn)[1]["code"],
                                 "not_found")


class AdminCommandTests(_CappedOwn):
    def test_the_admins_command_is_accepted_and_sent(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.own_command()
        self.assertEqual(res["state"], "accepted", res)
        cmd = self.cmd(res)
        self.assertEqual(cmd.principal_class, "admin")
        with self.captureOnCommitCallbacks(execute=True):
            attempt = self.dispatch(res)
        self.assertEqual(attempt.outcome, "sent")
        self.assertEqual(len(self.transport.writes), 1)

    def test_a_guests_command_is_refused_exactly_as_an_unknown_key(self):
        got = self.own_command(admin=False, request_id="g1")
        missing = self.own_command(admin=False, request_id="g2", key="nope")
        self.assertEqual(strip_at(got) | {"request_id": None}, strip_at(missing) | {"request_id": None})
        self.assertEqual((got["state"], got["reason"]), ("refused", "not_granted"))
        self.assertEqual(Command.objects.count(), 0)

    def test_no_ticket_is_needs_ticket_as_today(self):
        res = self.command(install=self.conn, ticket=None, request_id="n1", reasons=2)
        self.assertEqual((res["state"], res["reason"]), ("refused", "needs_ticket"))

    def test_the_final_check_lifts_the_cap_for_an_admin_command_only(self):
        """Accepted shared, then capped before dispatch: an admin's still goes."""
        capped([])
        res = self.own_command()
        self.assertEqual(res["state"], "accepted", res)
        capped([self.conn.app_id])
        with self.captureOnCommitCallbacks(execute=True):
            self.dispatch(res)
        self.assertEqual(len(self.transport.writes), 1)


# -- the browser seams, the Mercer Island repro ---------------------------------------------------------

class MercerIslandReproTests(S14Base):
    """PetKit on the guest list, no appliance-data opt-in, an admin at the wall screen holds Feed."""

    def setUp(self):
        super().setUp()
        from appliances.bindings import trusted_publisher

        type(self.install).objects.filter(pk=self.install.pk).update(publisher="blackdiamondhub")
        self.install.refresh_from_db()
        self.assertEqual(trusted_publisher(self.install), "blackdiamondhub")
        capped(["petkit"])
        for name in ("guest_can_use", "catalog_guest_can_use"):
            p = mock.patch.object(guest_access, name, side_effect=lambda app_id: app_id == "petkit")
            p.start()
            self.addCleanup(p.stop)

    def assert_guest_refusal(self, resp):
        """Exactly today's answer to a guest."""
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.content, b'{"ok": false, "error": "not_granted"}')

    def read_ticket(self, c):
        resp = post(c, "/_bdh/tickets/read", {"app_id": "petkit"})
        self.assertEqual(resp.status_code, 200, resp.content)
        sk = c.session.session_key
        return {"ticket": resp.json()["ticket"], "vid": visitor.vid(sk)}

    def page_ticket(self, c, control="feed"):
        return post(c, "/_bdh/tickets/page", {"app_id": "petkit", "key": self.feeder.key, "control": control,
                                               "value": 1, "request_id": uuid.uuid4().hex})

    def test_negative_control_shared_the_admin_feeds(self):
        capped(["petkit"], connectors=[self.install])
        self.assertEqual(self.redeem(self.prepared()).status_code, 200)
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_the_admin_gets_the_sheet(self):
        prep = self.prepared()
        self.assertEqual(prep["sheet"]["title"], "Kitchen feeder")

    def test_the_admin_feeds_prepare_redeem_send(self):
        prep = self.prepared()
        resp = self.redeem(prep)
        self.assertEqual(resp.status_code, 200, resp.content)
        cmd = Command.objects.get()
        self.assertEqual(cmd.principal_class, "admin")
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_a_cap_landing_after_prepare_doesnt_stop_the_admins_redeem(self):
        """``ScreenGate`` re-checks under the locks with the confirmation's principal."""
        capped(["petkit"], connectors=[self.install])
        prep = self.prepared()
        capped(["petkit"])
        self.assertEqual(self.redeem(prep).status_code, 200)
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_the_admins_page_ticket_seam_gets_past_the_cap(self):
        """Feed is a screen control: past visibility the mint says ``needs_screen`` (today: not_granted)."""
        resp = self.page_ticket(self.client_)
        self.assertEqual((resp.status_code, resp.json()["error"]), (409, "needs_screen"), resp.content)

    def test_next_allowed_with_the_admins_read_ticket(self):
        payload = {"key": self.feeder.key, "control": "feed", **self.read_ticket(self.client_)}
        self.assertEqual(self.ok("appliances.next_allowed", payload), {"next_allowed_at": None})

    def test_without_a_ticket_next_allowed_is_capped_as_today(self):
        """PetKit 0.3.0b2's page-load call: the app's own view, unchanged."""
        resp = self.call("appliances.next_allowed", {"key": self.feeder.key, "control": "feed"})
        self.assertEqual((resp.status_code, resp.json()["error"]["code"]), (404, "not_found"))

    def test_a_guest_is_refused_exactly_as_today(self):
        guest = page_client(None)
        self.assert_guest_refusal(self.prepare(guest))
        self.assert_guest_refusal(self.page_ticket(guest))
        self.assertFalse(Confirmation.objects.exists())
        payload = {"key": self.feeder.key, "control": "feed", **self.read_ticket(guest)}
        resp = self.call("appliances.next_allowed", payload)
        self.assertEqual((resp.status_code, resp.json()["error"]["code"]), (404, "not_found"))
        self.send_all()
        self.assertEqual(self.vendor.writes, [])

    def test_paused_still_comes_first(self):
        from appliances.control import quiesce

        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        resp = self.prepare()
        self.assertEqual((resp.status_code, resp.json()["error"]), (409, "paused"))


# -- the whole class: no seam with a principal drops it ----------------------------------------------------

class PrincipalGuardTests(SimpleTestCase):
    """Every ``access.visible`` call outside ``access`` names its principal (``principal=``), so a new seam
    can't quietly fall back to the app's capped view. ``principal=None`` is allowed only where written out,
    so a reviewer sees it."""

    ROOTS = ("appliances", "broker", "hub", "hub_settings", "hub_mcp")

    def calls(self):
        base = Path(settings.BASE_DIR)
        for root in self.ROOTS:
            for path in sorted((base / root).rglob("*.py")):
                rel = path.relative_to(base).as_posix()
                if "/tests/" in rel or "/migrations/" in rel or rel == "appliances/control/access.py":
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "visible" and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "access"):
                        yield f"{rel}:{node.lineno}", node

    def test_there_are_calls_to_check(self):
        self.assertGreaterEqual(len(list(self.calls())), 10)

    def test_every_call_names_its_principal(self):
        missing = [where for where, node in self.calls() if "principal" not in {k.arg for k in node.keywords}]
        self.assertEqual(missing, [])
