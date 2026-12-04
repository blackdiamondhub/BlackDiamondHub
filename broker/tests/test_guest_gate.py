"""The app gate on every direct way into an app (#469): the app's port (HTTP,
websocket, push), the shell, ``_bare``, ``_raw`` and ``_access``; revocation of
open connections; cache headers; the voice listen exception.

Test ids (T2, T19, ...) are the plan's on issue #469. Nothing here opens apps
to guests with ``open_to_guests``: the real ``GuestShares`` row decides.
"""
import asyncio
from unittest import mock

import httpx
from asgiref.sync import async_to_sync, sync_to_async
from bdh_sdk.identity import verify
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.test import TestCase, override_settings
from django.utils import timezone

from broker import lifecycle, proxy, visitor
from broker.models import AppInstall
from broker.tests.base import make_install, manifest, reset_broker
from broker.tests.test_proxy import FakeUpstream, response, run, scope
from broker.tokens import token_for
from hub import guest_access
from hub_settings import assistant_switch
from hub_settings.models import GuestShares

HOST = "hub.local"
DENIED_WS = [{"type": "websocket.close", "code": 4403}]


def set_shared(*ids):
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(ids), "revision": 1})
    guest_access.invalidate()


def guest_app(app_id="cams", **kw):
    fields = {"runtime": AppInstall.CONTAINER, "version": "1.2.0", "manifest_fetched_at": timezone.now(),
              "manifest": manifest(id=app_id)}
    fields.update(kw)
    return make_install(app_id, **fields)


class ForeverUpstream:
    """An app websocket that stays open and says nothing."""
    subprotocol = None
    close_code = None

    async def send(self, data):
        pass

    async def close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Event().wait()


class Stalled(httpx.AsyncByteStream):
    """A streamed body that sends one chunk and then nothing, ever."""

    async def __aiter__(self):
        yield b"first"
        await asyncio.Event().wait()


@override_settings(ALLOWED_HOSTS=[HOST])
class GateTestCase(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        set_shared()
        self.install = guest_app()
        self.port = self.install.port
        self.upstream = FakeUpstream()
        old = proxy.transport
        proxy.transport = httpx.MockTransport(self.upstream)
        self.addCleanup(setattr, proxy, "transport", old)
        self.ws_calls = []

    def user(self, name="stefan", **kw):
        return User.objects.create_user(name, password="x", **kw)

    def session_for(self, user):
        self.client.force_login(user)
        return self.client.cookies["sessionid"].value

    def get(self, path="/", session=None, port=None):
        headers = [("host", f"{HOST}:{port or self.port}")]
        if session:
            headers.append(("cookie", f"sessionid={session}"))
        return response(run(proxy.app_proxy, scope(port or self.port, path, headers=headers)))

    def ws(self, path="/live", session=None, origin=True, port=None):
        port = port or self.port
        headers = [("host", f"{HOST}:{port}")]
        if origin:
            headers.append(("origin", f"http://{HOST}:{port}"))
        if session:
            headers.append(("cookie", f"sessionid={session}"))
        return run(proxy.app_proxy, scope(port, path, kind="websocket", headers=headers))

    def fake_ws(self, upstream=None):
        async def connect(url, headers, subprotocols):
            self.ws_calls.append((url, dict(headers)))
            return upstream or ForeverUpstream()

        patcher = mock.patch.object(proxy, "_ws_connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def signed(self, request_index=-1, path="/"):
        req = self.upstream.requests[request_index]
        return verify(token_for(self.install), "GET", path, req.headers)


class PortGateTests(GateTestCase):
    """T2 (port surfaces) and T3: a guest gets the same answer for a hidden app
    as for no app at all, and the app is never reached."""

    def test_hidden_app_http_is_404_no_store(self):
        status, headers, body = self.get()
        self.assertEqual((status, body), (404, b"Not found"))
        self.assertEqual(headers["cache-control"], ["private, no-store"])
        self.assertEqual(self.upstream.requests, [])

    def test_denial_matches_a_port_with_no_app(self):
        # T3: same status, body and headers as an app port nobody is on.
        AppInstall.objects.filter(pk=self.install.pk).update(upstream="")
        reset_broker()
        missing = self.get()
        AppInstall.objects.filter(pk=self.install.pk).update(upstream="http://127.0.0.1:9201")
        reset_broker()
        hidden = self.get()
        self.assertEqual(hidden, missing)

    def test_shared_app_reaches_a_guest(self):
        set_shared("cams")
        status, headers, body = self.get()
        self.assertEqual((status, body), (200, b"hello"))
        self.assertEqual(headers["cache-control"], ["private, no-cache"])
        self.assertIn("Cookie", headers["vary"][0])
        self.assertEqual(self.signed()["mode"], "guest")

    def test_admin_reaches_a_hidden_app_with_private_caching(self):
        self.upstream.headers = [("cache-control", "public, max-age=60"), ("vary", "Accept")]
        session = self.session_for(self.user(is_staff=True))
        status, headers, _body = self.get(session=session)
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], ["private, max-age=60"])
        self.assertEqual(headers["vary"], ["Accept, Cookie"])

    def test_non_staff_account_is_a_guest(self):
        session = self.session_for(self.user())
        self.assertEqual(self.get(session=session)[0], 404)
        set_shared("cams")
        self.get(session=session)
        self.assertEqual(self.signed()["mode"], "guest")

    def test_each_kind_of_not_shared_is_denied(self):
        # T2: hidden, ineligible, disabled, updating (manifest older than the version change).
        cases = {
            "hidden": {},
            "ineligible": {"manifest": manifest(id="cams", tiles=[], hooks=[])},
            "disabled": {"enabled": False},
            "updating": {"manifest_fetched_at": None},
        }
        for name, change in cases.items():
            with self.subTest(name):
                AppInstall.objects.filter(app_id="cams").delete()
                guest_app(**change)
                reset_broker()
                set_shared() if name == "hidden" else set_shared("cams")
                self.assertEqual(self.get()[0], 404)
        self.assertEqual(self.upstream.requests, [])

    def test_websocket_denied_before_accept(self):
        self.fake_ws()
        self.assertEqual(self.ws(), DENIED_WS)
        self.assertEqual(self.ws_calls, [])

    def test_push_info_and_socket_denied(self):
        from broker import push

        status, headers, body = self.get(push.INFO_PATH)
        self.assertEqual((status, body), (404, b"Not found"))
        self.assertEqual(self.ws(push.WS_PATH), DENIED_WS)

    def test_denial_never_wakes_or_touches_the_app(self):
        # T4
        with mock.patch.object(lifecycle, "ensure_running") as wake, \
                mock.patch.object(lifecycle, "touch") as touch:
            self.get()
            self.ws()
            from broker import push
            self.get(push.INFO_PATH)
        wake.assert_not_called()
        touch.assert_not_called()


class NativeClientTests(GateTestCase):
    """T8: a websocket without an Origin (the kiosk) is anonymous, whatever
    cookie it carries; only the voice listen socket gets through for it."""

    def setUp(self):
        super().setUp()
        self.fake_ws()
        self.voice = guest_app("voice", upstream="http://127.0.0.1:9202",
                               manifest=manifest(id="voice", tiles=[], hooks=[]))
        reset_broker()

    def test_staff_cookie_without_origin_is_anonymous(self):
        session = self.session_for(self.user(is_staff=True))
        self.assertEqual(self.ws(session=session, origin=False), DENIED_WS)
        self.assertEqual(self.ws_calls, [])

    def test_listen_socket_passes_while_the_assistant_is_on(self):
        sent = self.ws(proxy.LISTEN_PATH, origin=False, port=self.voice.port)
        self.assertEqual(sent[0]["type"], "websocket.accept")
        self.assertNotIn("u", verify(token_for(self.voice), "GET", proxy.LISTEN_PATH, self.ws_calls[0][1]))

    def test_listen_socket_denied_when_the_assistant_is_off(self):
        assistant_switch.set_enabled(False, "admin")
        self.assertEqual(self.ws(proxy.LISTEN_PATH, origin=False, port=self.voice.port), DENIED_WS)

    def test_other_voice_paths_denied(self):
        for path in ("/voice/", "/voice/api/status.json", "/voice/api/listenx"):
            with self.subTest(path):
                self.assertEqual(self.ws(path, origin=False, port=self.voice.port), DENIED_WS)
        self.assertEqual(self.get("/voice/", port=self.voice.port)[0], 404)
        # A browser (Origin sent) doesn't get the exception either.
        self.assertEqual(self.ws(proxy.LISTEN_PATH, port=self.voice.port), DENIED_WS)

    def test_listen_only_on_the_voice_app(self):
        self.assertEqual(self.ws(proxy.LISTEN_PATH, origin=False), DENIED_WS)


class FreshPrincipalTests(GateTestCase):
    """T19 (R1): admission and the signed identity use one principal, resolved
    now, even while ``broker.visitor``'s identity cache is warm."""

    def setUp(self):
        super().setUp()
        self.staff = self.user(is_staff=True)
        self.session = self.session_for(self.staff)
        warm = visitor.for_session(self.session, f"{HOST}:{self.port}")
        self.assertTrue(warm["staff"])

    def changes(self):
        return {
            "logout": lambda: Session.objects.filter(session_key=self.session).delete(),
            "demotion": lambda: User.objects.filter(pk=self.staff.pk).update(is_staff=False),
        }

    def test_hidden_app_denied_after_logout_or_demotion(self):
        for name, change in self.changes().items():
            with self.subTest(name):
                self.assertEqual(self.get(session=self.session)[0], 200)
                change()
                status, headers, _body = self.get(session=self.session)
                self.assertEqual(status, 404)
                self.assertEqual(headers["cache-control"], ["private, no-store"])
                User.objects.filter(pk=self.staff.pk).update(is_staff=True)
                self.session = self.session_for(User.objects.get(pk=self.staff.pk))
                visitor.for_session(self.session, f"{HOST}:{self.port}")

    def test_shared_app_signed_as_guest_after_logout_or_demotion(self):
        set_shared("cams")
        for name, change in self.changes().items():
            with self.subTest(name):
                change()
                self.get(session=self.session)
                ident = self.signed()
                self.assertEqual(ident["mode"], "guest")
                self.assertFalse(ident.get("staff"))
                User.objects.filter(pk=self.staff.pk).update(is_staff=True)
                self.session = self.session_for(User.objects.get(pk=self.staff.pk))
                visitor.for_session(self.session, f"{HOST}:{self.port}")

    def test_websocket_and_push_after_logout(self):
        from broker import push

        self.fake_ws()
        Session.objects.filter(session_key=self.session).delete()
        self.assertEqual(self.ws(session=self.session), DENIED_WS)
        self.assertEqual(self.ws(push.WS_PATH, session=self.session), DENIED_WS)
        self.assertEqual(self.ws_calls, [])

    def test_websocket_signed_as_guest_after_demotion(self):
        set_shared("cams")
        self.fake_ws()
        User.objects.filter(pk=self.staff.pk).update(is_staff=False)
        sent = self.ws("/live", session=self.session)
        self.assertEqual(sent[0]["type"], "websocket.accept")
        ident = verify(token_for(self.install), "GET", "/live", self.ws_calls[0][1])
        self.assertEqual(ident["mode"], "guest")
        self.assertFalse(ident["staff"])

    def test_native_path_stays_anonymous(self):
        set_shared("cams")
        self.fake_ws()
        sent = self.ws("/talk", session=self.session, origin=False)
        self.assertEqual(sent[0]["type"], "websocket.accept")
        ident = verify(token_for(self.install), "GET", "/talk", self.ws_calls[0][1])
        self.assertNotIn("u", ident)
        self.assertEqual(ident["mode"], "guest")


class RevocationTests(GateTestCase):
    """T6: open connections end once access does (the recheck every
    ``RECHECK_EVERY`` seconds, made short here)."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(guest_access, "RECHECK_EVERY", 0.02)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _open_ws(self, path, headers, then):
        """Open a websocket, run ``then`` once it's accepted, return what the client got."""
        sent, accepted = [], asyncio.Event()

        async def receive():
            if not sent:
                return {"type": "websocket.connect"}
            await asyncio.Event().wait()

        async def send(message):
            sent.append(message)
            if message["type"] == "websocket.accept":
                accepted.set()

        task = asyncio.ensure_future(proxy.app_proxy(
            scope(self.port, path, kind="websocket", headers=headers), receive, send))
        await asyncio.wait_for(accepted.wait(), 5)
        await sync_to_async(then)()
        await asyncio.wait_for(task, 5)
        return sent

    def ws_until(self, then, session=None, path="/live", port=None, origin=True):
        port = port or self.port
        headers = [("host", f"{HOST}:{port}")]
        if origin:
            headers.append(("origin", f"http://{HOST}:{port}"))
        if session:
            headers.append(("cookie", f"sessionid={session}"))
        self.port = port
        return async_to_sync(self._open_ws)(path, headers, then)

    def test_guest_websocket_closed_on_unshare(self):
        set_shared("cams")
        self.fake_ws()
        sent = self.ws_until(lambda: set_shared())
        self.assertEqual(sent[0]["type"], "websocket.accept")
        self.assertEqual(sent[-1], {"type": "websocket.close", "code": 4403})

    def test_admin_websocket_closed_on_logout_and_demotion(self):
        self.fake_ws()
        for name in ("logout", "demotion"):
            with self.subTest(name):
                staff = self.user(f"s-{name}", is_staff=True)
                session = self.session_for(staff)
                change = (lambda: Session.objects.filter(session_key=session).delete()) if name == "logout" \
                    else (lambda: User.objects.filter(pk=staff.pk).update(is_staff=False))
                sent = self.ws_until(change, session=session)
                self.assertEqual(sent[-1], {"type": "websocket.close", "code": 4403})

    def test_listen_socket_closed_when_the_assistant_turns_off(self):
        voice = guest_app("voice", upstream="http://127.0.0.1:9202",
                          manifest=manifest(id="voice", tiles=[], hooks=[]))
        reset_broker()
        self.fake_ws()
        sent = self.ws_until(lambda: assistant_switch.set_enabled(False, "admin"),
                             path=proxy.LISTEN_PATH, port=voice.port, origin=False)
        self.assertEqual(sent[-1], {"type": "websocket.close", "code": 4403})

    def test_stalled_http_stream_ended_on_unshare(self):
        set_shared("cams")
        proxy.transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Stalled()))

        async def go():
            sent, started = [], asyncio.Event()

            async def receive():
                if not sent:
                    return {"type": "http.request", "body": b"", "more_body": False}
                await asyncio.Event().wait()

            async def send(message):
                sent.append(message)
                if message.get("body") == b"first":
                    started.set()

            task = asyncio.ensure_future(proxy.app_proxy(
                scope(self.port, "/stream", headers=[("host", f"{HOST}:{self.port}")]), receive, send))
            await asyncio.wait_for(started.wait(), 5)
            await sync_to_async(set_shared)()
            await asyncio.wait_for(task, 5)
            return sent

        sent = async_to_sync(go)()
        self.assertEqual(sent[-1], {"type": "http.response.body", "body": b""})

    def test_kept_while_still_allowed(self):
        set_shared("cams")
        with mock.patch.object(guest_access, "RECHECK_EVERY", 0.01):
            self.assertTrue(async_to_sync(self._still_open)())

    async def _still_open(self):
        who = await sync_to_async(visitor.principal)("", f"{HOST}:{self.port}")
        task = asyncio.ensure_future(proxy.watch("cams", who, f"{HOST}:{self.port}"))
        await asyncio.sleep(0.1)
        still = not task.done()
        task.cancel()
        return still


@override_settings(ALLOWED_HOSTS=[HOST, "testserver"])
class HubSurfaceTests(GateTestCase):
    """T2/T3 on the hub port: the shell, ``_bare``, ``_raw`` and ``_access``
    say the same for a hidden app as for one that doesn't exist."""

    def urls(self, app_id):
        return {
            "shell": f"/apps/{app_id}/",
            "shell_path": f"/apps/{app_id}/x/y",
            "bare": f"/apps/{app_id}/_bare/x",
            "raw": f"/apps/{app_id}/_raw/static/a.png",
            "access": f"/apps/{app_id}/_access",
        }

    def test_hidden_matches_unknown(self):
        hidden, unknown = self.urls("cams"), self.urls("nosuchapp")
        for name in hidden:
            with self.subTest(name):
                a, b = self.client.get(hidden[name]), self.client.get(unknown[name])
                self.assertEqual(a.status_code, 404)
                # The page links back to the address asked for; nothing else differs.
                self.assertEqual((a.status_code, a.content.replace(b"/apps/cams/", b"/apps/X/"), a["Cache-Control"]),
                                 (b.status_code, b.content.replace(b"/apps/nosuchapp/", b"/apps/X/"),
                                  b["Cache-Control"]))
                self.assertEqual(a["Cache-Control"], "private, no-store")

    def test_shell_says_not_available(self):
        resp = self.client.get("/apps/cams/")
        self.assertTemplateUsed(resp, "hub/not_available.html")

    def test_raw_never_wakes_a_hidden_app(self):
        from broker import remote

        with mock.patch.object(remote, "_wake") as wake, mock.patch.object(remote, "_ready") as ready:
            self.client.get("/apps/cams/_raw/static/a.png")
        wake.assert_not_called()
        ready.assert_not_called()

    def test_access_and_shell_for_shared_and_admin(self):
        set_shared("cams")
        self.assertEqual(self.client.get("/apps/cams/_access").status_code, 204)
        resp = self.client.get("/apps/cams/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "private, no-cache")
        self.assertIn("Cookie", resp["Vary"])
        set_shared()
        self.session_for(self.user(is_staff=True))
        self.assertEqual(self.client.get("/apps/cams/_access").status_code, 204)
        resp = self.client.get("/apps/cams/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Cache-Control"].startswith("private"))
