"""The control path is principal-aware: an admin at the screen gets the admin view, never the app's capped one.

M8's ``access.visible(..., principal=)`` lifts the app-level guest cap for ``"admin"``. ``view`` and ``history``
already pass the verified principal. The H2 control path didn't, so an app on the guest list whose own
appliances aren't shared with guests (PetKit at Mercer Island, Dec 10) refused its admin's every feed.

The rule under test (plan-principal-control.md):

- every control seam passes ``access.control_principal(cls)`` to ``visible``: confirm prepare and redeem (the
  session's, the confirmation's), the page-ticket mint (the session's), the broker command's gate (the
  ticket's claim) and the final check before send (the command's);
- an admin lifts the app-level cap only: grants, approval, the binding and the live row still decide;
- a guest keeps the app's capped view and each seam's own guest checks: byte for byte today's answers;
- a call with no verified viewer keeps the app's own capped view (the keyed reads, here, until a follow-up).
"""
import ast
import json
import uuid
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from appliances.control import access
from appliances.models import Appliance, Command, Confirmation
from broker import tickets
from hub import guest_access

from .base import mint_page, with_vid
from .test_consumer import ConsumerBase, session_for, set_shares
from .test_h2_s14 import S14Base, page_client, post
from .test_seam_e2e import GUEST_LIGHT


def capped(apps, connectors=()):
    """Save the guest list (``apps``, and the installs in ``connectors`` shared) and drop any cached copy."""
    set_shares(apps=apps, connectors=connectors)
    guest_access.invalidate()


VOLATILE = {"at", "request_id", "command_id", "ticket", "id", "redeem", "cancel", "expires_in"}


def strip_at(res):
    """A result without what differs call to call (times, ids, sealed tickets)."""
    return {k: v for k, v in res.items() if k not in VOLATILE}


def shape(resp):
    return resp.status_code, strip_at(json.loads(resp.content))


def as_before():
    """Today's code, for comparing: every control seam's principal dropped (the app's own view)."""
    return mock.patch.object(access, "control_principal", lambda cls: None, create=True)


def guest_usable(case, *app_ids):
    for name in ("guest_can_use", "catalog_guest_can_use"):
        p = mock.patch.object(guest_access, name, side_effect=lambda app_id: app_id in app_ids)
        p.start()
        case.addCleanup(p.stop)


# -- the broker command, for the water heater's own connector on the guest list ----------------------------

class _CappedOwn(ConsumerBase):
    """The water heater's own connector (``self.conn``, rheem_hpwh) on the guest list, its data not shared:
    its own view hides its heater."""

    def setUp(self):
        super().setUp()
        self.conn = self.install
        self.guest_sk = session_for(None)
        capped([self.conn.app_id])

    def page_ticket(self, admin=True, request_id="own", key="heater"):
        self.conn.refresh_from_db()
        sk = self.sk if admin else self.guest_sk
        # With the session's vid, as the hub's ticket view mints it (M8 vid gate).
        return mint_page(app_id=self.conn.app_id, install_pk=self.conn.pk, generation=self.conn.generation,
                         session_key=sk, user_id=self.admin.pk if admin else None,
                         principal_class="admin" if admin else "guest", key=key, control="mode",
                         value="eco", request_id=request_id)

    def own_command(self, admin=True, request_id="own", key="heater"):
        ticket = self.page_ticket(admin, request_id, key)
        return self.command(install=self.conn, key=key, ticket=ticket, request_id=request_id, reasons=2)


class AdminCommandTests(_CappedOwn):
    def test_negative_control_uncapped_the_admins_command_is_accepted(self):
        capped([])
        self.assertEqual(self.own_command()["state"], "accepted")

    def test_the_admins_command_is_accepted_and_sent(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.own_command()
        self.assertEqual(res["state"], "accepted", res)
        self.assertEqual(self.cmd(res).principal_class, "admin")
        with self.captureOnCommitCallbacks(execute=True):
            attempt = self.dispatch(res)
        self.assertEqual(attempt.outcome, "sent")
        self.assertEqual(len(self.transport.writes), 1)

    def test_no_ticket_is_needs_ticket_as_today(self):
        res = self.command(install=self.conn, ticket=None, request_id="n1", reasons=2)
        self.assertEqual((res["state"], res["reason"]), ("refused", "needs_ticket"))

    def test_the_final_check_lifts_the_cap_for_an_admin_command(self):
        """Accepted uncapped, then capped before dispatch: an admin's still goes."""
        capped([])
        res = self.own_command()
        self.assertEqual(res["state"], "accepted", res)
        capped([self.conn.app_id])
        with self.captureOnCommitCallbacks(execute=True):
            self.dispatch(res)
        self.assertEqual(len(self.transport.writes), 1)

    def test_an_unapproved_own_appliance_stays_refused_for_an_admin(self):
        Appliance.objects.filter(pk=self.heater.pk).update(approved_at=None)
        res = self.own_command()
        self.assertEqual((res["state"], res["reason"]), ("refused", "not_granted"))

    def test_without_a_ticket_the_keyed_reads_keep_the_apps_capped_view(self):
        """No verified viewer (SDK 0.66, PetKit 0.3.0b2): exactly today's answers (ticketed reads: follow-up)."""
        for op, payload, missing in (
                ("state", {"key": "heater"}, {"key": "nope"}),
                ("next_allowed", {"key": "heater", "control": "mode"}, {"key": "nope", "control": "mode"}),
                ("open_commands", {"key": "heater", "reasons": 2}, {"key": "nope", "reasons": 2})):
            with self.subTest(op):
                got = self.error(op, payload, self.conn)
                self.assertEqual(got, self.error(op, missing, self.conn))
                self.assertEqual(got[1]["code"], "not_found")


class GuestByteIdenticalCommandTests(_CappedOwn):
    """Ruling (b): a guest's broker command answers exactly as before the fix, capped or shared."""

    def compare(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                capped([self.conn.app_id], connectors=[self.conn] if shared else [])
                now = self.own_command(admin=False, request_id=f"g-{shared}")
                with as_before():
                    then = self.own_command(admin=False, request_id=f"b-{shared}")
                self.assertEqual(strip_at(now), strip_at(then))
                self.assertNotEqual(now["state"], "accepted")

    def test_a_guests_command_is_byte_identical(self):
        self.compare()


class GuestByteIdenticalPrepareTests(_CappedOwn):
    """Ruling (b) at prepare: a guest asking for the heater (shared, so the cap isn't what stops it) gets
    today's answer; giving a guest ``GUEST_P`` there would answer ``not_granted`` before ``not_needed``."""

    def setUp(self):
        super().setUp()
        from appliances.bindings import trusted_publisher

        type(self.conn).objects.filter(pk=self.conn.pk).update(publisher="blackdiamondhub")
        self.conn.refresh_from_db()
        self.assertEqual(trusted_publisher(self.conn), "blackdiamondhub")
        guest_usable(self, self.conn.app_id)

    def ask(self, c, url):
        return post(c, url, {"app_id": self.conn.app_id, "key": "heater", "control": "mode", "value": "eco",
                             "request_id": uuid.uuid4().hex})

    def test_a_guests_prepare_and_page_ticket_are_byte_identical(self):
        for shared in (False, True):
            capped([self.conn.app_id], connectors=[self.conn] if shared else [])
            for url in ("/_bdh/confirm/prepare", "/_bdh/tickets/page"):
                with self.subTest(shared=shared, url=url):
                    now = self.ask(page_client(None), url)
                    with as_before():
                        then = self.ask(page_client(None), url)
                    self.assertEqual(shape(now), shape(then))
        self.assertFalse(Confirmation.objects.exists())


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
        guest_usable(self, "petkit")

    def page_ticket(self, c, control="feed"):
        return post(c, "/_bdh/tickets/page", {"app_id": "petkit", "key": self.feeder.key, "control": control,
                                               "value": 1, "request_id": uuid.uuid4().hex})

    def test_negative_control_shared_the_admin_feeds(self):
        capped(["petkit"], connectors=[self.install])
        self.assertEqual(self.redeem(self.prepared()).status_code, 200)
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_the_admin_gets_the_sheet(self):
        self.assertEqual(self.prepared()["sheet"]["title"], "Kitchen feeder")

    def test_the_admin_feeds_prepare_redeem_send(self):
        resp = self.redeem(self.prepared())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Command.objects.get().principal_class, "admin")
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

    def test_a_cap_landing_after_redeem_doesnt_stop_the_admins_send(self):
        """``FinalPrincipal`` re-checks before the send with the command's principal."""
        capped(["petkit"], connectors=[self.install])
        self.assertEqual(self.redeem(self.prepared()).status_code, 200)
        capped(["petkit"])
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_the_admins_page_ticket_seam_gets_past_the_cap(self):
        """Feed is a screen control: past visibility the mint says ``needs_screen`` (today: not_granted)."""
        resp = self.page_ticket(self.client_)
        self.assertEqual((resp.status_code, resp.json()["error"]), (409, "needs_screen"), resp.content)

    def test_without_a_ticket_next_allowed_is_capped_as_today(self):
        """PetKit 0.3.0b2's page-load call: the app's own view, unchanged (its Feed doesn't depend on it)."""
        resp = self.call("appliances.next_allowed", {"key": self.feeder.key, "control": "feed"})
        self.assertEqual((resp.status_code, resp.json()["error"]["code"]), (404, "not_found"))

    def test_a_guest_is_refused_exactly_as_today(self):
        guest = page_client(None)
        for resp in (self.prepare(guest), self.page_ticket(guest)):
            self.assertEqual(resp.status_code, 403, resp.content)
            self.assertEqual(json.loads(resp.content), {"ok": False, "error": "not_granted"})
        self.assertFalse(Confirmation.objects.exists())
        self.send_all()
        self.assertEqual(self.vendor.writes, [])

    def test_paused_still_comes_first(self):
        from appliances.control import quiesce

        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        resp = self.prepare()
        self.assertEqual((resp.status_code, resp.json()["error"]), (409, "paused"))


class NonScreenPageTicketTests(S14Base):
    """Review LOW 1: a non-screen control, end to end. The admin's browser mints a real page ticket at
    ``/_bdh/tickets/page`` and PetKit consumes it in ``appliances.command``: the mint, the broker gate and the
    final check each pass the admin's principal, so a capped PetKit still sends its admin's command."""

    extension = GUEST_LIGHT

    def setUp(self):
        super().setUp()
        type(self.install).objects.filter(pk=self.install.pk).update(publisher="blackdiamondhub")
        self.install.refresh_from_db()
        guest_usable(self, "petkit")
        capped(["petkit"])

    def mint_and_send(self, c):
        rid = uuid.uuid4().hex
        resp = post(c, "/_bdh/tickets/page", {"app_id": "petkit", "key": self.feeder.key, "control": "petkit_light",
                                              "value": True, "request_id": rid})
        if resp.status_code != 200:
            return resp, None
        # The vid is the browser's, as SDK 0.67 sends it from the app's signed identity (M8 vid gate).
        res = self.ok("appliances.command", with_vid({"key": self.feeder.key, "control": "petkit_light", "value": True,
                                                      "request_id": rid, "ticket": resp.json()["ticket"], "reasons": 2}))
        return resp, res

    def test_negative_control_shared_the_admins_ticket_sends(self):
        capped(["petkit"], connectors=[self.install])
        _, res = self.mint_and_send(self.client_)
        self.assertEqual(res["state"], "accepted", res)
        self.seam.send(Command.objects.get(pk=res["command_id"]))
        self.assertEqual(self.vendor.writes, [True])

    def test_the_admins_real_page_ticket_is_consumed_and_sent_past_the_cap(self):
        resp, res = self.mint_and_send(self.client_)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(res["state"], "accepted", res)
        cmd = Command.objects.get(pk=res["command_id"])
        self.assertEqual(cmd.principal_class, "admin")
        self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [True])

    def test_a_guests_mint_is_refused_and_nothing_is_sent(self):
        resp, res = self.mint_and_send(page_client(None))
        self.assertEqual((resp.status_code, json.loads(resp.content)), (403, {"ok": False, "error": "not_granted"}))
        self.assertIsNone(res)
        self.assertFalse(Command.objects.exists())
        self.assertEqual(self.vendor.writes, [])


class GuestByteIdenticalSeamTests(S14Base):
    """Ruling (b) on PetKit's seams, with its guest control: capped and shared, a guest's answers are today's."""

    extension = GUEST_LIGHT

    def setUp(self):
        super().setUp()
        type(self.install).objects.filter(pk=self.install.pk).update(publisher="blackdiamondhub")
        self.install.refresh_from_db()
        guest_usable(self, "petkit")

    def ask(self, url, control, value):
        return post(page_client(None), url, {"app_id": "petkit", "key": self.feeder.key, "control": control,
                                             "value": value, "request_id": uuid.uuid4().hex})

    def test_a_guests_seam_answers_are_byte_identical(self):
        for shared in (False, True):
            capped(["petkit"], connectors=[self.install] if shared else [])
            for url, control, value in (("/_bdh/confirm/prepare", "feed", 1),
                                        ("/_bdh/tickets/page", "petkit_light", True),
                                        ("/_bdh/tickets/page", "feed", 1)):
                with self.subTest(shared=shared, url=url, control=control):
                    now = self.ask(url, control, value)
                    with as_before():
                        then = self.ask(url, control, value)
                    self.assertEqual(shape(now), shape(then))


# -- the whole class: no seam with a principal drops it ----------------------------------------------------

class ControlPrincipalTests(SimpleTestCase):
    def test_an_admin_lifts_the_cap_a_guest_and_the_app_keep_it(self):
        self.assertEqual(access.control_principal("admin"), access.ADMIN_P)
        for cls in ("guest", None, "hub", ""):
            with self.subTest(cls=cls):
                self.assertIsNone(access.control_principal(cls))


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

    def test_every_control_seam_uses_control_principal(self):
        """The five control seams: a CONTROL ``visible`` call takes ``access.control_principal(...)``."""
        bad = []
        for where, node in self.calls():
            if len(node.args) > 1 and ast.unparse(node.args[1]) == "access.CONTROL":
                kw = {k.arg: ast.unparse(k.value) for k in node.keywords}
                if not kw.get("principal", "").startswith("access.control_principal(") and "view.py" not in where:
                    bad.append(where)
        self.assertEqual(bad, [])
