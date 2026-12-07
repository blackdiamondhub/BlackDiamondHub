"""M3 PR2: the page-ticket mint (``POST /_bdh/tickets/page``, plan §4) and the ticket format (seam S5)."""
import json
import time

from django.conf import settings
from django.contrib.sessions.models import Session
from django.middleware.csrf import CSRF_SESSION_KEY, _get_new_csrf_string
from django.test import Client
from unittest import mock

from appliances.control import principals
from broker import ticket_views, tickets
from hub import guest_access

from .test_consumer import ConsumerBase, consumer_install

URL = "/_bdh/tickets/page"
ORIGIN = "http://testserver"


class MintTests(ConsumerBase):
    def setUp(self):
        super().setUp()
        ticket_views.limiter.reset()
        self.addCleanup(ticket_views.limiter.reset)
        self.page = Client(enforce_csrf_checks=True)
        self.page.force_login(self.admin)
        self.csrf = self.token_for(self.page)

    @staticmethod
    def token_for(client):
        session = client.session
        secret = _get_new_csrf_string()
        session[CSRF_SESSION_KEY] = secret
        session.save()
        return secret

    def post(self, body=None, client=None, csrf="ok", origin=ORIGIN, site="same-origin", **extra):
        client = client or self.page
        body = {"app_id": "dash", "key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                **(body or {})}
        headers = {}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.csrf if csrf == "ok" else csrf
        if origin:
            headers["HTTP_ORIGIN"] = origin
        if site:
            headers["HTTP_SEC_FETCH_SITE"] = site
        headers.update(extra)
        return client.post(URL, json.dumps(body), content_type="application/json", **headers)

    def assertNo(self, resp, code, status):
        self.assertEqual((resp.status_code, resp.json()), (status, {"ok": False, "error": code}), resp.content)
        self.assertEqual(resp["Cache-Control"], "no-store")

    def test_a_ticket_for_exactly_this_command(self):
        resp = self.post()
        self.assertEqual(resp.status_code, 200, resp.content)
        got = resp.json()
        self.assertEqual((got["ok"], got["expires_in"]), (True, tickets.TTL))
        self.app.refresh_from_db()
        claim = tickets.verify(got["ticket"], app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                               key="heater", control="mode", value="eco", request_id="r1")
        self.assertEqual((claim.uid, claim.cls, claim.sk), (self.admin.pk, "admin", self.page.session.session_key))
        self.assertEqual(self.command(ticket=got["ticket"])["state"], "accepted")

    def test_the_refusals_in_the_seams_order(self):
        self.assertNo(self.page.get(URL), "method_not_allowed", 405)
        self.assertNo(self.post(csrf=None), "csrf_failed", 403)
        self.assertNo(self.post(csrf="x" * 32), "csrf_failed", 403)
        # Django's CSRF check refuses a foreign Origin itself, first (csrf_failed precedes bad_origin).
        self.assertNo(self.post(origin="http://evil.example"), "csrf_failed", 403)
        with mock.patch("broker.ticket_views._csrf_ok", return_value=True):
            self.assertNo(self.post(origin="http://evil.example"), "bad_origin", 403)
        self.assertNo(self.post(origin=None), "bad_origin", 403)
        self.assertNo(self.post(site="cross-site"), "bad_origin", 403)
        self.assertNo(self.post({"value": None, "request_id": ""}), "bad_request", 400)
        self.assertNo(self.post({"app_id": "nope"}), "unknown_app", 404)
        self.assertNo(self.post({"key": "nope"}), "not_granted", 403)
        consumer_install("nosee", perms=("alerts",))
        self.assertNo(self.post({"app_id": "nosee"}), "not_granted", 403)
        self.assertNo(self.post({"control": "nope"}), "unknown_control", 404)
        self.assertNo(self.post({"value": "turbo"}), "invalid_value", 400)
        self.assertEqual(self.post().status_code, 200)

    def test_no_sec_fetch_site_header_is_fine(self):
        self.assertEqual(self.post(site=None).status_code, 200)

    def test_a_signed_out_page_is_not_signed_in(self):
        Session.objects.filter(session_key=self.page.session.session_key).delete()
        resp = self.post(csrf=None)  # its CSRF token went with the session
        self.assertEqual(resp.json()["error"], "csrf_failed")
        page = Client(enforce_csrf_checks=True)
        page.force_login(self.admin)
        self.csrf = self.token_for(page)
        sk = page.session.session_key
        with mock.patch("broker.ticket_views._csrf_ok", return_value=True):
            Session.objects.filter(session_key=sk).delete()
            self.assertNo(self.post(client=page), "not_signed_in", 401)

    def test_rate_limited_per_session_with_retry_after(self):
        codes = [self.post({"request_id": f"r{i}"}).status_code for i in range(10)]
        self.assertEqual(codes, [200] * 10)
        resp = self.post({"request_id": "r11"})
        self.assertEqual((resp.status_code, resp.json()["error"]), (429, "rate_limited"))
        self.assertGreater(resp.json()["retry_after"], 0)

    def test_a_guest_page_on_an_app_not_shared_is_unknown_app(self):
        guest = Client(enforce_csrf_checks=True)
        self.csrf = self.token_for(guest)
        self.assertNo(self.post(client=guest), "unknown_app", 404)

    def test_a_guest_page_gets_a_guest_ticket_for_a_guest_target_only(self):
        guest = Client(enforce_csrf_checks=True)
        self.csrf = self.token_for(guest)
        # The water heater stands in for a guest-commandable type (M8's no-heater rule is tested on its own).
        with mock.patch.object(guest_access, "guest_can_use", return_value=True), \
                mock.patch("appliances.control.access.GUEST_CONTROL_FORBIDDEN", frozenset()):
            self.assertNo(self.post(client=guest), "not_granted", 403)  # rheem_hpwh isn't shared
            with mock.patch("appliances.control.access.guest_target", return_value=True):
                resp = self.post(client=guest)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.app.refresh_from_db()
        claim = tickets.verify(resp.json()["ticket"], app_id="dash", install_pk=self.app.pk,
                               generation=self.app.generation, key="heater", control="mode", value="eco",
                               request_id="r1")
        self.assertEqual((claim.uid, claim.cls, claim.sk), (None, "guest", guest.session.session_key))

    def test_the_shell_frame_carries_the_mint_url(self):
        from django.template.loader import get_template

        src = get_template("broker/shell.html").template.source
        self.assertIn("data-ticket-url=\"{% url 'ticket_page' %}\"", src)
        self.assertIn("data-csrf=\"{{ csrf_token }}\"", src)


class FormatTests(ConsumerBase):
    def test_keys_are_separate_per_use(self):
        self.assertNotEqual(tickets.derive(tickets.INFO), tickets.derive(principals.REF_INFO))
        sealed = principals.seal("abc")
        with self.assertRaises(tickets.BadTicket):
            tickets.verify(tickets.PREFIX + sealed, app_id="dash", install_pk=self.app.pk,
                           generation=self.app.generation, key="heater", control="mode", value="eco", request_id="r1")
        self.assertEqual(principals.unseal(sealed), "abc")
        self.assertEqual(principals.unseal(self.mint()[len(tickets.PREFIX):]), "")

    def test_opaque_and_bounded(self):
        t = self.mint()
        self.assertTrue(t.startswith("bdhpt1."))
        self.assertNotIn(self.sk, t)
        self.assertNotIn("heater", t)
        with self.assertRaises(tickets.BadTicket):
            tickets.verify("bdhpt1." + "A" * 3000, app_id="dash", install_pk=self.app.pk,
                           generation=self.app.generation, key="heater", control="mode", value="eco", request_id="r1")

    def test_expiry(self):
        t = self.mint()
        self.app.refresh_from_db()
        args = dict(app_id="dash", install_pk=self.app.pk, generation=self.app.generation, key="heater",
                    control="mode", value="eco", request_id="r1")
        tickets.verify(t, now=time.time() + tickets.TTL - 1, **args)
        with self.assertRaises(tickets.BadTicket):
            tickets.verify(t, now=time.time() + tickets.TTL + 2, **args)

    def test_the_value_is_compared_normalised(self):
        t = self.mint(control="setpoint", value=50.0)
        self.app.refresh_from_db()
        args = dict(app_id="dash", install_pk=self.app.pk, generation=self.app.generation, key="heater",
                    control="setpoint", request_id="r1")
        tickets.verify(t, value=50.0, **args)
        with self.assertRaises(tickets.BadTicket):
            tickets.verify(t, value=51.0, **args)

    def test_the_secret_key_is_bound(self):
        t = self.mint()
        self.app.refresh_from_db()
        with self.settings(SECRET_KEY=settings.SECRET_KEY + "x"):
            with self.assertRaises(tickets.BadTicket):
                tickets.verify(t, app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                               key="heater", control="mode", value="eco", request_id="r1")
