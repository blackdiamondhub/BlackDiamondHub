"""Hub→app signing while a token change is pending (#505, lead ruling on open point 2).

The app may still run the previous token or already the new one: the previous
one signs first; after the app refuses the signature, the new one is tried
once, and its acceptance confirms the change. No other retries.
"""
from unittest import mock

import httpx
from bdh_sdk.identity import app_token, verify
from django.conf import settings
from django.core.cache import cache
from django.test import TestCase

from broker import lifecycle, proxy, remote
from broker.models import AppInstall

from .base import make_install, open_to_guests, reset_broker
from .test_proxy import Body, ProxyTestCase, response, run, scope

REFUSED = "not signed by the hub"  # what the SDK runtime answers


def token(gen):
    return app_token(settings.SECRET_KEY, "cams", gen)


class _AnyNonce:
    def add(self, *_a, **_k):
        return True


def signed_with(method, path, headers, body=None):
    """The generation (1 or 2) whose token signed ``headers``, or None."""
    return next((g for g in (1, 2) if verify(token(g), method, path, headers, body=body,
                                             nonces=_AnyNonce()) is not None), None)


def pend(install):
    """A change from generation 1 to 2 that isn't confirmed yet."""
    AppInstall.objects.filter(pk=install.pk).update(generation=2, previous_generation=1, settings_pending=True)
    install.refresh_from_db()


class SignedApp:
    """The app's runtime behind ``requests.request``, running generation ``gen``'s token."""

    def __init__(self, gen):
        self.gen = gen
        self.signed = []  # the generation each call was signed with (None: neither)

    def __call__(self, method, url, data=None, headers=None, timeout=None):
        path = url.split("9201", 1)[1]
        gen = signed_with(method, path, headers or {}, body=data or b"")
        self.signed.append(gen)
        ok = gen is not None and gen == self.gen
        resp = mock.Mock(status_code=200 if ok else 403, text="" if ok else REFUSED)
        resp.json.return_value = {"result": "Done"}
        return resp


class RemotePendingTokenTests(TestCase):
    def setUp(self):
        open_to_guests(self)
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.install = make_install()
        pend(self.install)

    def call(self, app):
        with mock.patch("broker.remote.requests.request", side_effect=app):
            return remote.call_hook("cams", "run_action", row_id="r", action_id="a")

    def row(self):
        return AppInstall.objects.values("generation", "settings_pending", "previous_generation").get()

    def test_an_app_on_the_previous_token_works_with_no_retry(self):
        app = SignedApp(1)
        self.assertEqual(self.call(app), "Done")
        self.assertEqual(app.signed, [1])
        self.assertEqual(self.row(), {"generation": 2, "settings_pending": True, "previous_generation": 1})

    def test_an_app_on_the_new_token_takes_one_retry_that_confirms(self):
        app = SignedApp(2)
        self.assertEqual(self.call(app), "Done")
        self.assertEqual(app.signed, [1, 2])
        self.assertEqual(self.row(), {"generation": 2, "settings_pending": False, "previous_generation": None})
        # Confirmed: the next call signs with the new token only, and the old one is retired.
        self.assertEqual(self.call(app), "Done")
        self.assertEqual(app.signed, [1, 2, 2])
        from broker.tokens import authenticate
        self.assertIsNone(authenticate(token(1)))
        self.assertEqual(authenticate(token(2)).app_id, "cams")

    def test_both_refused_surfaces_the_error(self):
        app = SignedApp(None)
        with self.assertRaisesMessage(remote.RemoteError, "HTTP 403"):
            self.call(app)
        self.assertEqual(app.signed, [1, 2], "exactly one retry")
        self.assertEqual(self.row(), {"generation": 2, "settings_pending": True, "previous_generation": 1})

    def test_a_failed_retry_never_confirms(self):
        # Reviewer delta item 5: the old token refused, the new one answered
        # with an error: not the specified confirmation.
        app = SignedApp(2)

        def broken(*args, **kwargs):
            resp = app(*args, **kwargs)
            if resp.status_code == 200:
                resp.status_code, resp.text = 500, "Internal Server Error"
            return resp

        with self.assertRaisesMessage(remote.RemoteError, "HTTP 500"):
            self.call(broken)
        self.assertEqual(app.signed, [1, 2], "exactly one retry")
        self.assertEqual(self.row(), {"generation": 2, "settings_pending": True, "previous_generation": 1})

    def test_the_app_signing_with_its_new_token_confirms(self):
        from broker.tokens import authenticate

        self.assertEqual(authenticate(token(1)).app_id, "cams")  # the old token: still pending
        self.assertTrue(self.row()["settings_pending"])
        self.assertEqual(authenticate(token(2)).app_id, "cams")
        self.assertEqual(self.row(), {"generation": 2, "settings_pending": False, "previous_generation": None})
        self.assertIsNone(authenticate(token(1)))

    def test_the_apps_own_403_is_not_retried(self):
        resp = mock.Mock(status_code=403, text="Admins only")
        with mock.patch("broker.remote.requests.request", return_value=resp) as req:
            with self.assertRaisesMessage(remote.RemoteError, "HTTP 403"):
                remote.call_hook("cams", "run_action", row_id="r", action_id="a")
        self.assertEqual(req.call_count, 1)
        self.assertTrue(self.row()["settings_pending"])

    def test_no_pending_change_signs_once_with_the_current_token(self):
        AppInstall.objects.update(settings_pending=False, previous_generation=None)
        app = SignedApp(2)
        self.assertEqual(self.call(app), "Done")
        self.assertEqual(app.signed, [2])
        app = SignedApp(1)
        with self.assertRaises(remote.RemoteError):
            self.call(app)
        self.assertEqual(app.signed, [2], "no fallback to an old token without a pending change")

    def test_a_change_made_elsewhere_is_seen_through_a_cached_install(self):
        # The cached install still says generation 1, not pending; the row is read.
        AppInstall.objects.update(generation=1, settings_pending=False, previous_generation=None)
        self.install.refresh_from_db()
        remote._installs["cams"] = self.install
        pend(AppInstall.objects.get())
        app = SignedApp(2)
        self.assertEqual(self.call(app), "Done")
        self.assertEqual(app.signed, [1, 2])
        self.assertFalse(self.row()["settings_pending"])


class SignedUpstream:
    """The app behind the proxy's httpx transport, running generation ``gen``'s token."""

    def __init__(self, gen):
        self.gen = gen
        self.signed = []

    def __call__(self, request):
        gen = signed_with(request.method, request.url.raw_path.decode(), request.headers)
        self.signed.append(gen)
        if gen is not None and gen == self.gen:
            return httpx.Response(200, stream=Body(b"hello"))
        return httpx.Response(403, stream=Body(REFUSED.encode()))


class ProxyPendingTokenTests(ProxyTestCase):
    def setUp(self):
        super().setUp()
        pend(self.install)
        lifecycle._running_until[self.install.app_id] = 1e12
        self.addCleanup(lifecycle._running_until.pop, self.install.app_id, None)

    def get(self, gen):
        app = SignedUpstream(gen)
        proxy.transport = httpx.MockTransport(app)
        status, _h, body = response(run(proxy.app_proxy, scope(self.port, "/cameras/")))
        return app, status, body

    def pending(self):
        return AppInstall.objects.get().settings_pending

    def test_page_on_the_previous_token(self):
        app, status, body = self.get(1)
        self.assertEqual((status, body, app.signed), (200, b"hello", [1]))
        self.assertTrue(self.pending())

    def test_page_on_the_new_token_retries_once_and_confirms(self):
        app, status, body = self.get(2)
        self.assertEqual((status, body, app.signed), (200, b"hello", [1, 2]))
        self.assertFalse(self.pending())
        app, status, _b = self.get(2)
        self.assertEqual((status, app.signed), (200, [2]))

    def test_a_page_retry_that_fails_never_confirms(self):
        app = SignedUpstream(2)

        def broken(request):
            resp = app(request)
            return httpx.Response(502, stream=Body(b"bad gateway")) if resp.status_code == 200 else resp

        proxy.transport = httpx.MockTransport(broken)
        status, _h, _b = response(run(proxy.app_proxy, scope(self.port, "/cameras/")))
        self.assertEqual((status, app.signed), (502, [1, 2]))
        self.assertTrue(self.pending())

    def test_page_refused_by_both_passes_the_403_through(self):
        app, status, body = self.get(None)
        self.assertEqual((status, body, app.signed), (403, REFUSED.encode(), [1, 2]))
        self.assertTrue(self.pending())

    def test_websocket_on_the_new_token_retries_once_and_confirms(self):
        calls = []

        class Refused(Exception):
            status_code = 403

        class Upstream:
            subprotocol = None

            async def send(self, data):
                pass

            async def close(self):
                pass

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        async def connect(url, headers, subprotocols):
            gen = signed_with("GET", "/cams/live", dict(headers))
            calls.append(gen)
            if gen != 2:
                raise Refused("server rejected WebSocket connection: HTTP 403")
            return Upstream()

        old = proxy._ws_connect
        proxy._ws_connect = connect
        self.addCleanup(setattr, proxy, "_ws_connect", old)
        sent = run(proxy.app_proxy, scope(self.port, "/cams/live", kind="websocket", headers=[
            ("host", "hub.local:9100"), ("origin", "http://hub.local:9100")]))
        self.assertEqual(sent[0]["type"], "websocket.accept")
        self.assertEqual(calls, [1, 2])
        self.assertFalse(self.pending())
