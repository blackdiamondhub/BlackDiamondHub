from django.contrib.auth.models import User
from django.test import Client, TestCase


class CsrfFailureTests(TestCase):
    """A post that fails CSRF (the session, which holds the token, has ended) tells a page's fetch
    whether it's still signed in, as JSON hubReply reads; a browser's form post keeps Django's page."""

    URL = "/hub/api/units/"

    def test_a_fetch_from_an_ended_session_is_told_to_sign_in(self):
        for accept in ("application/json", "*/*", ""):
            with self.subTest(accept=accept):
                r = Client(enforce_csrf_checks=True).post(self.URL, {"units": "imperial"}, HTTP_ACCEPT=accept)
                self.assertEqual(r.status_code, 403)
                self.assertEqual(r.json(), {"ok": False, "error": "csrf", "signed_in": False})

    def test_a_signed_in_fetch_with_a_stale_token_is_not_told_to_sign_in(self):
        c = Client(enforce_csrf_checks=True)
        c.force_login(User.objects.create_user("a", is_staff=True))
        r = c.post(self.URL, {"units": "imperial"}, HTTP_ACCEPT="application/json", HTTP_X_CSRFTOKEN="stale")
        self.assertEqual(r.status_code, 403)
        self.assertIs(r.json()["signed_in"], True)

    def test_a_form_post_still_gets_the_page(self):
        r = Client(enforce_csrf_checks=True).post(self.URL, {"units": "imperial"},
                                                  HTTP_ACCEPT="text/html,application/xhtml+xml,*/*;q=0.8")
        self.assertEqual(r.status_code, 403)
        self.assertIn(b"CSRF verification failed", r.content)
