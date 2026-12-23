"""The account hooks end to end in hub mode (#592, review A10): the hub's real signer (``remote.signed_request``,
the install's own token, the visitor identity) against a real headless SDK runtime in another process, the
connector a small plugin that writes down what each hook was given.

- A signed-in admin's page read reaches the app with that admin's identity and the hub's ``cred_rev``; the
  machine list it answers for that revision is the list the Machines card draws, and a tap carries the same.
- Anyone else is refused: the hub never asks for a leased wall screen, and the runtime itself answers 403 to
  a non-admin identity signed with the real token, without calling the hook.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from broker import remote, visitor
from broker.tests.base import auth, make_install, reset_broker

from . import account, store, vault
from .models import AppSetting
from .test_account import LAN, LAUNDRY, PLUGINS, SERIALS, ge_manifest

PKG = '''
import json, os
from bdh_sdk import appliances as ap

DATA = os.environ["BDH_DATA_DIR"]


def _log(**kw):
    with open(os.path.join(DATA, "calls.jsonl"), "a") as f:
        f.write(json.dumps(kw) + "\\n")


def _mode():
    try:
        with open(os.path.join(DATA, "mode")) as f:
            return f.read().strip()
    except OSError:
        return "ok"


def account(user, cred_rev):
    _log(hook="account", uid=user.uid, username=user.username, staff=user.is_staff, cred_rev=cred_rev)
    if _mode() == "code":
        return ap.AccountState("needs_mfa", challenge="c-live-1", purpose="mfa", mfa_stage="code")
    return ap.AccountState("ok", machines=("AB123456", "CD789012"), machines_cred_rev=cred_rev)


def accept(challenge, user, cred_rev, deadline, *, action, code=None):
    _log(hook="accept", uid=user.uid, username=user.username, cred_rev=cred_rev, action=action,
         challenge=challenge, code_ok=code == "482913")
    return ap.AccountResult("accepted", "ok")
'''

PLUGIN = '''
from bdh_sdk.plugins import SECRET, PluginSpec, Setting

spec = PluginSpec(id="smarthq", app="smarthq", kind="connector", headless=True, connector="smarthq",
                  appliance_types=("laundry/1",),
                  settings=(Setting("email", "Email"), Setting("password", "Password", type=SECRET)), account="smarthq.account",
                  account_accept="smarthq.accept", account_settings=("email", "password"), lifecycle="always")
'''

# The headless ASGI application behind a plain threaded HTTP server (the hub image has no uvicorn).
SERVER = '''
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from bdh_sdk import runtime
from bdh_sdk.runtime import headless

spec = runtime.app_spec()
headless.setup(spec)
app = headless.application(spec)


class Handler(BaseHTTPRequestHandler):
    def handle_one(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        sent, chunks = [], [raw]

        async def receive():
            return {"type": "http.request", "body": chunks.pop(0) if chunks else b"", "more_body": False}

        async def send(message):
            sent.append(message)

        path, _, query = self.path.partition("?")
        scope = {"type": "http", "method": self.command, "path": path, "raw_path": path.encode(),
                 "query_string": query.encode(),
                 "headers": [(k.lower().encode(), v.encode()) for k, v in self.headers.items()]}
        asyncio.run(app(scope, receive, send))
        body = b"".join(m.get("body", b"") for m in sent[1:])
        self.send_response(sent[0]["status"])
        for k, v in sent[0].get("headers", []):
            if k.lower() != b"content-length":
                self.send_header(k.decode(), v.decode())
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = handle_one

    def log_message(self, *a):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print("PORT", server.server_address[1], flush=True)
server.serve_forever()
'''


@override_settings(HUB_PLUGINS=PLUGINS, ALLOWED_HOSTS=["*"])
class HubModeAccountTests(TestCase):
    databases = {"default", "history"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = cls.tmp.name
        pkg = Path(tmp, "smarthq")
        pkg.mkdir()
        (pkg / "__init__.py").write_text(PKG, encoding="utf-8")
        (pkg / "plugin.py").write_text(PLUGIN, encoding="utf-8")
        dist = Path(tmp, "smarthq-0.1.dist-info")
        dist.mkdir()
        (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: smarthq\nVersion: 0.1\n")
        (dist / "entry_points.txt").write_text("[blackdiamondhub.plugins]\nsmarthq = smarthq.plugin:spec\n")
        cls.data = tmp

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        super().tearDownClass()

    def start_app(self, token):
        env = {k: v for k, v in os.environ.items() if not k.startswith("BDH_") and k != "DJANGO_SETTINGS_MODULE"}
        env.update(BDH_APP_ID="smarthq", BDH_APP_TOKEN=token, BDH_DATA_DIR=self.data, PYTHONPATH=self.data)
        proc = subprocess.Popen([sys.executable, "-c", textwrap.dedent(SERVER)], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.kill)
        line = proc.stdout.readline()
        if not line.startswith("PORT "):
            proc.wait(10)
            self.fail(line + proc.stderr.read()[-3000:])
        return int(line.split()[1])

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x05" * 32)))
        self.addCleanup(vault.set_provider, None)
        store.clear()
        self.addCleanup(store.clear)
        for name in ("calls.jsonl", "mode"):
            Path(self.data, name).unlink(missing_ok=True)
        self.install = make_install("smarthq", manifest=ge_manifest(), upstream="http://127.0.0.1:1")
        port = self.start_app(auth(self.install).split(" ", 1)[1])  # the install's own token
        self.install.upstream = f"http://127.0.0.1:{port}"
        self.install.save(update_fields=["upstream"])
        from appliances import registry

        registry.record("smarthq", "", self.install.manifest)
        self.admin = get_user_model().objects.create_user("stefan", password="pw", is_staff=True)
        self.client.force_login(self.admin)
        AppSetting.objects.create(app_id="smarthq", key="email", value="s@example.com")
        vault.set_secret("smarthq", "password", "pw-not-shown")
        for serial, name in zip(SERIALS, ("Home Washer Dryer", "BDL Left", "BDL Right")):
            resp = self.client.post("/_broker/rpc/appliances.register",
                                    json.dumps({"local_id": serial, "type": LAUNDRY, "name": name,
                                                "identity": {"model": "PFQ97HSPV2RS"}}),
                                    content_type="application/json", SERVER_PORT="8099",
                                    HTTP_AUTHORIZATION=auth(self.install))
            self.assertEqual(resp.status_code, 200, resp.content)

    def calls(self):
        path = Path(self.data, "calls.jsonl")
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def test_a_signed_in_admin_identity_cred_rev_and_the_list_agree(self):
        html = self.client.get("/settings/app/smarthq/", **LAN).content.decode()
        rev = account.install_cred_rev(self.install)
        (call,) = self.calls()
        self.assertEqual((call["hook"], call["uid"], call["username"], call["staff"], call["cred_rev"]),
                         ("account", self.admin.pk, "stefan", True, rev))
        # The app's list for that revision is the one drawn: two of the three found machines, no third.
        self.assertIn('aria-label="Listen to Home Washer Dryer"', html)
        self.assertIn('aria-label="Listen to BDL Left"', html)
        self.assertNotIn('aria-label="Listen to BDL Right"', html)
        # A tap goes out with the same admin and revision, and the code only in its body.
        Path(self.data, "mode").write_text("code")
        self.client.get("/settings/app/smarthq/", **LAN)
        got = self.client.post(reverse("hub_settings_app_account", args=["smarthq"]),
                               {"action": "mfa_verify", "challenge": "c-live-1", "code": "482 913"}, **LAN).json()
        self.assertEqual(got["outcome"], "accepted")
        tap = [c for c in self.calls() if c["hook"] == "accept"]
        self.assertEqual(len(tap), 1)
        self.assertEqual((tap[0]["uid"], tap[0]["cred_rev"], tap[0]["action"], tap[0]["code_ok"]),
                         (self.admin.pk, rev, "mfa_verify", True))

    def test_a_wall_screen_is_never_asked_for(self):
        from wallscreens.core import SESSION_DEVICE

        s = self.client.session
        s[SESSION_DEVICE] = "wall-1"
        s.save()
        with mock.patch("wallscreens.core.lease_allows", return_value=True):
            html = self.client.get("/settings/app/smarthq/", **LAN).content.decode()
        self.assertEqual(self.calls(), [])
        self.assertNotIn("Listen to", html)

    def test_the_runtime_refuses_a_non_admin_identity(self):
        from django.contrib.sessions.backends.db import SessionStore

        guest = get_user_model().objects.create_user("guest")
        req = RequestFactory().get("/", HTTP_HOST="192.168.1.179:8000")
        req.user, req.session = guest, SessionStore()
        resp = remote.signed_request(self.install, "POST", "/_bdh/hook",
                                     {"hook": "account", "cred_rev": account.install_cred_rev(self.install)},
                                     identity=visitor.for_request(req), wake=False)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.calls(), [])
        # And the hub's own read never dispatches for them.
        self.client.force_login(guest)
        self.assertEqual(account.read_state(req, self.install)[0], None)
        self.assertEqual(self.calls(), [])
