"""Settings -> Wall screens and the kiosk app's endpoints: who may do what, enrolment, wording."""
import json
from datetime import datetime, timedelta, timezone as dt_tz
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import Client
from django.utils import timezone

from hub import screens
from wallscreens import core, views
from wallscreens.models import EnrollCode, ScreenLease, WallScreen

from .rig import IP, Sent, Wall, admin, guest_user, stay, stays_with_ids
from .test_core import WallTestCase

BASE = "/settings/wall-screens/"


class RoleMatrixTests(WallTestCase):
    """Every Settings endpoint: anonymous and non-admin get nothing; admins get through."""

    def setUp(self):
        super().setUp()
        self.wall = Wall().boot()
        self.pat = guest_user()

    def endpoints(self):
        i = self.wall.id
        return [("get", BASE), ("get", BASE + "rows/"), ("post", BASE + "admin-stays/"),
                ("post", BASE + "set-up/"), ("get", BASE + "op/abc/"),
                ("post", f"{BASE}{i}/sign-in/"), ("post", f"{BASE}{i}/sign-out/"),
                ("post", f"{BASE}{i}/rename/"), ("post", f"{BASE}{i}/remove/")]

    def test_anonymous_and_guests_are_refused(self):
        for who in (None, "pat"):
            c = Client()
            if who:
                c.login(username=who, password="pw-" + who)
            for method, url in self.endpoints():
                with Sent() as sent:
                    r = getattr(c, method)(url, {"name": "X", "on": "1"})
                self.assertIn(r.status_code, (302, 403), f"{who} {method} {url}")
                if r.status_code == 403 and r.get("Content-Type", "").startswith("application/json"):
                    # Only a session that has ended is told to sign in again (hub/reply.js).
                    self.assertIs(r.json().get("signed_in"), who is not None, url)
                self.assertEqual(sent.grants(), [], url)
        self.assertTrue(WallScreen.objects.filter(pk=self.wall.screen.pk, name="Kitchen").exists())
        self.assertFalse(self.wall.user().is_authenticated)
        self.assertFalse(core.rule()["on"])

    def test_signed_in_wall_screen_of_a_guest_user_is_refused(self):
        """A screen signed in as a non-admin (it can't be by grant, but by password) can't drive Settings."""
        r = self.wall.client.post("/accounts/login/", {"username": "pat", "password": "pw-pat"},
                                  HTTP_X_CSRFTOKEN=self.wall.csrf)
        self.assertIn(r.status_code, (200, 302))
        with Sent() as sent:
            r = self.wall.client.post(f"{BASE}{self.wall.id}/sign-in/", HTTP_X_CSRFTOKEN=self.wall.csrf)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(sent.grants(), [])

    def test_admins_get_through(self):
        c = Client()
        c.login(username="stefan", password="pw-stefan")
        self.assertEqual(c.get(BASE).status_code, 200)
        self.assertEqual(c.get(BASE + "rows/").status_code, 200)
        with Sent() as sent:
            r = c.post(f"{BASE}{self.wall.id}/sign-in/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["state"], "pending")
        self.assertEqual(len(sent.grants()), 1)
        self.assertEqual(c.get(BASE + "op/" + r.json()["op"] + "/").json()["state"], "pending")

    def test_settings_posts_need_csrf(self):
        c = Client(enforce_csrf_checks=True)
        c.login(username="stefan", password="pw-stefan")
        with Sent() as sent:
            r = c.post(f"{BASE}{self.wall.id}/sign-in/")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(sent.grants(), [])

    def test_get_cannot_sign_in(self):
        c = Client()
        c.login(username="stefan", password="pw-stefan")
        with Sent() as sent:
            r = c.get(f"{BASE}{self.wall.id}/sign-in/")
        self.assertEqual(r.status_code, 405)
        self.assertEqual(sent.grants(), [])

    def test_device_endpoints_need_the_credential(self):
        c = Client(enforce_csrf_checks=True)
        for url in ("/wall-screens/device/check-in/", "/wall-screens/device/redeem/"):
            for auth in ("", "BDH-Screen nope:" + "a" * 40, f"BDH-Screen {self.wall.id}:" + "a" * 40):
                r = c.post(url, "{}", content_type="application/json", HTTP_AUTHORIZATION=auth)
                self.assertIn(r.status_code, (401, 403), f"{url} {auth[:12]}")


class EnrolTests(WallTestCase):
    def at_screen(self, user="stefan"):
        """A kiosk WebView, not set up yet, with ``user`` signed in at it."""
        c = Client(enforce_csrf_checks=True, HTTP_USER_AGENT="BDHDisplay/1.18", REMOTE_ADDR=IP)
        c.get("/accounts/login/")
        csrf = c.session.get("_csrftoken") or ""
        c.post("/accounts/login/", {"username": user, "password": "pw-" + user}, HTTP_X_CSRFTOKEN=csrf)
        return c, c.session.get("_csrftoken")

    def start(self, c, csrf, name="Great room"):
        r = c.post(BASE + "set-up/", {"name": name}, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["code"]

    def enrol(self, c, csrf, code, secret="s" * 43):
        return c.post("/wall-screens/device/enrol/", json.dumps({"code": code, "secret": secret, "version": "1.18"}),
                      content_type="application/json", HTTP_X_CSRFTOKEN=csrf)

    def test_set_up_at_the_screen(self):
        c, csrf = self.at_screen()
        code = self.start(c, csrf)
        r = self.enrol(c, csrf, code)
        self.assertEqual(r.status_code, 200, r.content)
        screen = WallScreen.objects.get(public_id=r.json()["id"])
        self.assertEqual(screen.name, "Great room")
        self.assertEqual(screen.secret_hash, core._hash("s" * 43))
        self.assertNotIn("s" * 43, json.dumps(list(WallScreen.objects.values()), default=str))
        # This session is the screen's, signed in at the screen.
        lease = ScreenLease.objects.get(screen=screen)
        self.assertEqual((lease.session_key, lease.reason), (c.session.session_key, ScreenLease.LOCAL))
        # The credential now works.
        r = c.post("/wall-screens/device/check-in/", "{}", content_type="application/json",
                   HTTP_AUTHORIZATION=f"BDH-Screen {screen.public_id}:{'s' * 43}")
        self.assertEqual(r.status_code, 200)
        # And Settings there shows it as "This screen".
        rows = c.get(BASE + "rows/").json()["rows"]
        self.assertEqual([(x["name"], x["this"]) for x in rows], [("Great room", True)])

    def test_code_is_one_use(self):
        c, csrf = self.at_screen()
        code = self.start(c, csrf)
        self.assertEqual(self.enrol(c, csrf, code).status_code, 200)
        self.assertEqual(self.enrol(c, csrf, code, "t" * 43).status_code, 409)
        self.assertEqual(WallScreen.objects.count(), 1)

    def test_code_from_another_session_is_refused(self):
        """A code read off one admin's phone can't enrol some other device."""
        phone = Client()
        phone.login(username="stefan", password="pw-stefan")
        code = phone.post(BASE + "set-up/", {"name": "Evil"}).json()["code"]
        c, csrf = self.at_screen()
        r = self.enrol(c, csrf, code)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "wrong session"))
        self.assertEqual(WallScreen.objects.count(), 0)
        # A refused try spends the code: the phone can't use it after either.
        self.assertTrue(EnrollCode.objects.get().used)

    def test_expired_code_is_refused(self):
        c, csrf = self.at_screen()
        code = self.start(c, csrf)
        EnrollCode.objects.update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.enrol(c, csrf, code).json()["error"], "expired")

    def test_needs_an_admin_still_signed_in(self):
        c, csrf = self.at_screen()
        code = self.start(c, csrf)
        self.stefan.is_staff = False
        self.stefan.save()
        self.assertEqual(self.enrol(c, csrf, code).json()["error"], "not an admin")

    def test_weak_or_malformed_secret_is_refused(self):
        c, csrf = self.at_screen()
        for secret in ("short", "s" * 31, "s p" * 20, None, 5):
            code = self.start(c, csrf)
            self.assertEqual(self.enrol(c, csrf, code, secret).status_code, 409, repr(secret))
        self.assertEqual(WallScreen.objects.count(), 0)

    def test_enrol_needs_csrf(self):
        c, csrf = self.at_screen()
        code = self.start(c, csrf)
        r = c.post("/wall-screens/device/enrol/", json.dumps({"code": code, "secret": "s" * 43}),
                   content_type="application/json")
        self.assertEqual(r.status_code, 403)

    def test_remove_signs_out_and_forgets_the_credential(self):
        wall = Wall().boot()
        self.signed_in(wall)
        key = wall.session_key
        c = Client()
        c.login(username="sarah", password="pw-sarah")
        with Sent() as sent:
            r = c.post(f"{BASE}{wall.id}/remove/")
        self.assertEqual(r.json(), {"ok": True, "was_in": True, "name": "Kitchen"})
        self.assertFalse(WallScreen.objects.filter(public_id=wall.id).exists())
        self.assertFalse(core._store().exists(key))
        self.assertEqual(len(sent.signouts(wall.channel)), 1)
        self.assertEqual(wall.check_in().status_code, 401, "the app forgets its credential on a 401")

    def test_rename(self):
        wall = Wall()
        c = Client()
        c.login(username="stefan", password="pw-stefan")
        r = c.post(f"{BASE}{wall.id}/rename/", {"name": "  Great   room "})
        self.assertEqual(r.json()["name"], "Great room")
        self.assertEqual(c.post(f"{BASE}{wall.id}/rename/", {"name": "  "}).status_code, 400)


class SettingsPageTests(WallTestCase):
    def setUp(self):
        super().setUp()
        self.c = Client()
        self.c.login(username="stefan", password="pw-stefan")

    def rows(self):
        return {r["name"]: r for r in self.c.get(BASE + "rows/").json()["rows"]}

    def test_row_states(self):
        online = Wall("Kitchen").boot()
        signed = Wall("Great room").boot()
        self.signed_in(signed, self.sarah)
        Wall("Games room")
        rows = self.rows()
        self.assertEqual((rows["Kitchen"]["state"], rows["Kitchen"]["text"], rows["Kitchen"]["meta"]),
                         ("guest", "Guest view", "Online"))
        self.assertEqual((rows["Great room"]["state"], rows["Great room"]["text"]), ("in", "Signed in as Sarah"))
        self.assertTrue(rows["Great room"]["meta"].startswith("By Sarah, "))
        self.assertEqual((rows["Games room"]["state"], rows["Games room"]["text"]), ("off", "Offline"))
        screens.reset()
        self.assertEqual(self.rows()["Great room"]["text"], "Offline, signed in as Sarah")
        del online

    def test_veto_meta(self):
        wall = Wall().boot()
        core.set_rule(True, self.stefan, self.stefan)
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        self.assertTrue(self.rows()["Kitchen"]["meta"].startswith("For the admin stay, since "))
        with Sent():
            self.c.post(f"{BASE}{wall.id}/sign-out/")
        meta = self.rows()["Kitchen"]["meta"]
        self.assertTrue(meta.startswith("Signed out by you, just now"), meta)
        self.assertTrue(meta.endswith("Stays signed out until the admin stay ends."), meta)

    def test_page_renders_states_and_empty(self):
        r = self.c.get(BASE)
        self.assertContains(r, "No wall screen is set up yet.")
        self.assertNotContains(r, "Not set up for remote sign-in", msg_prefix="setup row only on a kiosk")
        Wall().boot()
        r = self.c.get(BASE)
        self.assertContains(r, "Sign in as Stefan")
        self.assertContains(r, "Times are ")

    def test_setup_row_only_on_a_kiosk_not_yet_set_up(self):
        c = Client(HTTP_USER_AGENT="Mozilla/5.0 BDHDisplay/1.18")
        c.login(username="stefan", password="pw-stefan")
        self.assertContains(c.get(BASE), "Not set up for remote sign-in")

    def test_admin_stays_switch(self):
        with patch("wallscreens.core.stays_installed", return_value=True):
            r = self.c.post(BASE + "admin-stays/", {"on": "1", "user": str(self.sarah.pk)})
            self.assertEqual(r.status_code, 302)
            self.assertEqual(core.rule(), {"on": True, "user": self.sarah})
            r = self.c.post(BASE + "admin-stays/", {})
            self.assertEqual(core.rule(), {"on": False, "user": self.sarah}, "the choice is kept")
            page = self.c.get(r["Location"])
            self.assertContains(page, "Saved. The wall screens stay as they are until you sign them out.")

    def test_admin_stays_switch_refuses_a_non_admin_principal(self):
        pat = guest_user()
        with patch("wallscreens.core.stays_installed", return_value=True):
            self.c.post(BASE + "admin-stays/", {"on": "1", "user": str(pat.pk)})
        self.assertEqual(core.rule()["user"], self.stefan, "falls back to the admin saving it")

    def test_switch_without_stays_stays_off(self):
        with patch("wallscreens.core.stays_installed", return_value=False):
            self.c.post(BASE + "admin-stays/", {"on": "1"})
            self.assertFalse(core.rule()["on"])
            self.assertContains(self.c.get(BASE), "Needs the Stays app. Add it in Settings")

    def test_without_stable_stay_ids_the_switch_is_disabled_and_stays_off(self):
        stays_with_ids(False)
        with patch("wallscreens.core.stays_installed", return_value=True):
            page = self.c.get(BASE)
            self.assertContains(page, "Can't be used yet: Stays doesn't tell one stay from the next.")
            self.assertRegex(page.content.decode(), r'<input[^>]*id="wsc-on"[^>]*disabled')
            self.c.post(BASE + "admin-stays/", {"on": "1", "user": str(self.stefan.pk)})
            self.assertFalse(core.rule()["on"], "fails closed")
            stays_with_ids(True)
            self.c.post(BASE + "admin-stays/", {"on": "1", "user": str(self.stefan.pk)})
            self.assertTrue(core.rule()["on"], "control: with ids it saves on")
            self.assertNotRegex(self.c.get(BASE).content.decode(), r'<input[^>]*id="wsc-on"[^>]*disabled')

    def test_now_lines(self):
        tz = views._tz()
        self.assertEqual(views._now_line(core.UNKNOWN, None, tz),
                         "Can't reach Stays right now, so it isn't known if an admin stay is on. "
                         "Signing in by hand still works.")
        self.assertIn("Signing in by hand still works.", views._now_line(core.NOID, {"key": ""}, tz))
        self.assertEqual(views._now_line(core.NONE, None, tz), "No admin stay now.")

    def test_set_up_row_starts_with_an_empty_name(self):
        c = Client(HTTP_USER_AGENT="Mozilla/5.0 BDHDisplay/1.18")
        c.login(username="stefan", password="pw-stefan")
        html = c.get(BASE).content.decode()
        self.assertRegex(html, r'<input[^>]*id="wsc-setup-name"[^>]*placeholder="Like Great room"')
        self.assertNotRegex(html, r'<input[^>]*id="wsc-setup-name"[^>]*value=')
        self.assertRegex(html, r'<button[^>]*id="wsc-setup-go"[^>]*disabled')
        self.assertIn("Set it up to sign it in and out from Settings on a phone.", html)

    def test_off_by_default(self):
        self.assertEqual(core.rule(), {"on": False, "user": None})


class WhenTests(WallTestCase):
    tz = ZoneInfo("America/Phoenix")

    def test_times(self):
        now = datetime(2026, 12, 5, 19, 0, tzinfo=self.tz)
        self.assertEqual(views.when(now - timedelta(seconds=20), now, self.tz), "just now")
        self.assertEqual(views.when(datetime(2026, 12, 5, 16, 12, tzinfo=self.tz), now, self.tz), "4:12 PM")
        self.assertEqual(views.when(datetime(2026, 12, 4, 21, 42, tzinfo=self.tz), now, self.tz),
                         "Yesterday, 9:42 PM")
        self.assertEqual(views.when(datetime(2026, 12, 2, 14, 0, tzinfo=self.tz), now, self.tz), "Wed 2:00 PM")
        self.assertEqual(views.when(datetime(2026, 11, 20, 14, 0, tzinfo=self.tz), now, self.tz),
                         "Nov 20, 2:00 PM")

    def test_tz_note(self):
        now = datetime(2026, 12, 5, 19, 0, tzinfo=dt_tz.utc)
        self.assertEqual(views.tz_note(self.tz, now), "Times are MST (UTC-7).")
        self.assertEqual(views.tz_note(ZoneInfo("UTC"), now), "Times are UTC.")
        self.assertEqual(views.tz_note(ZoneInfo("America/Sao_Paulo"), now), "Times are UTC-3.")
        self.assertEqual(views.tz_note(ZoneInfo("Asia/Kolkata"), now), "Times are IST (UTC+5:30).")
